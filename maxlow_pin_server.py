"""
Maxlow Player Cam - automatic online pairing server (TEST BRANCH: auto-pairing-v181)

No PINs, codes or shared secrets.

How a player is identified
--------------------------
Each browser sends its own Autodarts sign-in token. The server asks
Autodarts' own profile endpoint (api.autodarts.com/user/v1/profile) who the
token belongs to, and accepts it only when Autodarts answers with the same
user ID the token names. (Older Keycloak tokens are checked against
Autodarts' public signing keys instead.) The token is used for that check
only: it is never logged or stored, and it is sent nowhere except Autodarts.

How players are paired
----------------------
A browser says: "I am in match M and my opponent is user O" (both read from
the Autodarts match state). The server pairs two browsers ONLY when both
verified identities name each other in the same match. Nobody can join a
room by guessing a match ID, and every signalling message is relayed only
to that one paired opponent.

Endpoints
---------
GET /          status (JSON)
GET /ws/auto   WebSocket for automatic pairing

Environment variables (all optional)
------------------------------------
MAXLOW_AUTODARTS_ISSUERS  comma-separated allow-list of Autodarts sign-in issuers.
                          Default: https://login.autodarts.com/realms/autodarts,
                                   https://login.autodarts.io/realms/autodarts
                          Keys come from <issuer>/protocol/openid-connect/certs.
MAXLOW_AUTODARTS_AUDIENCE if set, the token's aud must contain this value
MAXLOW_ALLOWED_ORIGINS    comma-separated Origin allow-list, e.g.
                          https://play.autodarts.io  (empty = allow any)
MAXLOW_ICE_SERVERS        JSON list of RTCIceServer objects sent to both
                          players, e.g. to add a TURN relay. Default: Google STUN.
PORT                      default 8000
"""

import asyncio
import hashlib
import json
import os
import time
import uuid

try:  # aiohttp is only needed to run the web server, not the unit tests
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

import jwt
from jwt import PyJWKClient


# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------

# Autodarts has used both .io and .com sign-in domains. Keys are only ever
# fetched for an issuer on this allow-list, never from a URL the client sends.
ISSUERS = [
    i.strip().rstrip("/")
    for i in os.environ.get(
        "MAXLOW_AUTODARTS_ISSUERS",
        os.environ.get(
            "MAXLOW_AUTODARTS_ISSUER",
            "https://login.autodarts.com/realms/autodarts,"
            "https://login.autodarts.io/realms/autodarts",
        ),
    ).split(",")
    if i.strip()
]
ISSUER = ISSUERS[0]
# Current Autodarts sign-in (issuer https://api.autodarts.com/auth): the token
# is confirmed by asking Autodarts' own profile endpoint, which only answers a
# valid, unexpired token and returns that account's user ID. The URL is fixed
# here (never taken from the token), so tokens are only ever sent to Autodarts.
PROFILE_ISSUERS = [
    i.strip().rstrip("/")
    for i in os.environ.get("MAXLOW_AUTODARTS_PROFILE_ISSUERS", "https://api.autodarts.com/auth").split(",")
    if i.strip()
]
PROFILE_URL = os.environ.get("MAXLOW_AUTODARTS_PROFILE_URL", "https://api.autodarts.com/user/v1/profile")
AUDIENCE = os.environ.get("MAXLOW_AUTODARTS_AUDIENCE", "").strip() or None
ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get("MAXLOW_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}
DEFAULT_ICE = [{"urls": "stun:stun.l.google.com:19302"}]

RELAY_TYPES = {"offer", "answer", "ice"}
HELLO_TIMEOUT = 15
MAX_MESSAGE = 256 * 1024


def load_ice_servers():
    raw = os.environ.get("MAXLOW_ICE_SERVERS", "").strip()
    if not raw:
        return DEFAULT_ICE
    try:
        value = json.loads(raw)
        if isinstance(value, list) and value:
            return value
    except ValueError:
        pass
    print("MAXLOW_ICE_SERVERS is not a JSON list - using default STUN")
    return DEFAULT_ICE


ICE_SERVERS = load_ice_servers()


# ------------------------------------------------------------------
# Autodarts token verification
# ------------------------------------------------------------------

class AuthError(Exception):
    pass


class TokenVerifier:
    """Confirms who an Autodarts sign-in token belongs to.

    - Keycloak issuers (ISSUERS): signature checked against the public JWKS.
    - Current Autodarts issuer (PROFILE_ISSUERS): Autodarts' profile endpoint
      confirms the token and returns the account ID, which must equal `sub`.
    """

    def __init__(self, issuers=None, audience=AUDIENCE, jwk_clients=None,
                 profile_issuers=None, profile_fetch=None):
        self.issuers = [i.rstrip("/") for i in (issuers or ISSUERS)]
        self.profile_issuers = [i.rstrip("/") for i in (profile_issuers or PROFILE_ISSUERS)]
        self.audience = audience
        self.jwk_clients = dict(jwk_clients or {})
        self.profile_fetch = profile_fetch or fetch_profile
        self.cache = {}   # sha256(token) -> (user_id, expires_at)

    def _client(self, issuer):
        client = self.jwk_clients.get(issuer)
        if client is None:
            client = PyJWKClient(
                issuer + "/protocol/openid-connect/certs",
                cache_keys=True, lifespan=3600, timeout=10,
            )
            self.jwk_clients[issuer] = client
        return client

    def verify_sync(self, token):
        if not isinstance(token, str) or token.count(".") != 2 or len(token) > 8192:
            raise AuthError("Malformed token")
        try:
            # Read the unverified issuer only to choose WHICH allow-listed
            # key set to check against; the signature check below decides.
            issuer = str(jwt.decode(token, options={"verify_signature": False}).get("iss", "")).rstrip("/")
        except jwt.PyJWTError:
            raise AuthError("Malformed token") from None
        if issuer not in self.issuers:
            raise AuthError(f"Token issuer not allowed: {issuer[:80]}")
        try:
            signing_key = self._client(issuer).get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "RS384", "RS512", "PS256", "ES256"],
                issuer=issuer,
                audience=self.audience,
                leeway=30,
                options={
                    "require": ["exp", "iss", "sub"],
                    "verify_aud": self.audience is not None,
                },
            )
        except jwt.PyJWTError as error:
            raise AuthError(f"Token rejected: {type(error).__name__}") from None
        except Exception:
            raise AuthError("Token check unavailable") from None

        return canonical_uuid(claims.get("sub"), "Token subject")

    async def verify(self, token):
        if not isinstance(token, str) or token.count(".") != 2 or len(token) > 8192:
            raise AuthError("Malformed token")
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise AuthError("Malformed token") from None
        issuer = str(claims.get("iss", "")).rstrip("/")
        if issuer in self.profile_issuers:
            return await self.verify_with_profile(token, claims)
        # PyJWKClient fetches keys with blocking urllib, so keep it off the loop.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.verify_sync, token)

    async def verify_with_profile(self, token, claims):
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or exp < time.time() - 30:
            raise AuthError("Token expired")
        sub = canonical_uuid(claims.get("sub"), "Token subject")
        key = hashlib.sha256(token.encode()).hexdigest()
        hit = self.cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]
        try:
            status, profile = await self.profile_fetch(token)
        except Exception:
            raise AuthError("Autodarts sign-in check unavailable") from None
        if status != 200 or not isinstance(profile, dict):
            raise AuthError("Autodarts did not accept the sign-in")
        account = canonical_uuid(profile.get("id"), "Autodarts account")
        if account != sub:
            raise AuthError("Sign-in does not match the Autodarts account")
        if len(self.cache) > 5000:
            self.cache.clear()
        self.cache[key] = (account, min(exp, time.time() + 600))
        return account


async def fetch_profile(token):
    """Ask Autodarts who this token belongs to. Returns (status, json-or-None)."""
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(PROFILE_URL, headers={
            "Authorization": "Bearer " + token, "Accept": "application/json",
        }) as resp:
            body = None
            if resp.status == 200:
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = None
            return resp.status, body


def canonical_uuid(value, label):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise AuthError(f"{label} is not a valid ID") from None


# ------------------------------------------------------------------
# Pairing rooms (no aiohttp dependency, so it can be unit-tested)
# ------------------------------------------------------------------

class Member:
    def __init__(self, conn, user, opponent):
        self.conn = conn          # needs async send_json(dict) and async close(code, message)
        self.user = user
        self.opponent = opponent
        self.session = uuid.uuid4().hex
        self.joined = time.time()


class Rooms:
    def __init__(self, ice_servers=None):
        self.rooms = {}           # match_id -> {user_id: Member}
        self.ice_servers = ice_servers or ICE_SERVERS
        self.lock = asyncio.Lock()

    @staticmethod
    async def _send(member, data):
        try:
            await member.conn.send_json(data)
        except Exception:
            pass

    def peer_of(self, match, member):
        room = self.rooms.get(match, {})
        peer = room.get(member.opponent)
        if peer and peer.opponent == member.user and room.get(member.user) is member:
            return peer
        return None

    async def join(self, match, member):
        """Add a verified member. Returns False if the room is unavailable."""
        replaced = None
        async with self.lock:
            room = self.rooms.setdefault(match, {})
            others = [u for u in room if u != member.user]
            # A match room only ever holds its two players. A third user,
            # or a user naming someone other than the player already waiting
            # (and vice versa), is refused.
            for other in others:
                if other != member.opponent or room[other].opponent != member.user:
                    if not room:
                        self.rooms.pop(match, None)
                    return False
            replaced = room.get(member.user)   # same player reconnecting
            room[member.user] = member

        if replaced is not None:
            try:
                await replaced.conn.close(code=4000, message=b"Replaced by new connection")
            except Exception:
                pass

        await self._send(member, {"type": "waiting", "id": member.session})

        peer = self.peer_of(match, member)
        if peer:
            # The newest arrival makes the WebRTC offer. The waiting player
            # resets any old connection when it receives "paired".
            await self._send(peer, {
                "type": "paired", "peer": member.session,
                "initiator": False, "iceServers": self.ice_servers,
            })
            await self._send(member, {
                "type": "paired", "peer": peer.session,
                "initiator": True, "iceServers": self.ice_servers,
            })
        return True

    async def relay(self, match, member, data):
        kind = data.get("type")
        if kind not in RELAY_TYPES:
            return False
        peer = self.peer_of(match, member)
        if not peer:
            return False
        if data.get("target") not in (None, "", peer.session):
            return False
        out = {k: v for k, v in data.items() if k in ("type", "offer", "answer", "candidate")}
        out["from"] = member.session
        out["target"] = peer.session
        await self._send(peer, out)
        return True

    async def leave(self, match, member, reason="left"):
        async with self.lock:
            room = self.rooms.get(match)
            if not room or room.get(member.user) is not member:
                return
            room.pop(member.user, None)
            peer = room.get(member.opponent)
            if not room:
                self.rooms.pop(match, None)
        # Keep the opponent's socket open: they go back to waiting, so a
        # quick reconnect (page refresh, network blip) re-pairs automatically.
        if peer is not None and peer.opponent == member.user:
            await self._send(peer, {"type": "peer_left", "reason": reason})


ROOMS = Rooms()
VERIFIER = None


def get_verifier():
    global VERIFIER
    if VERIFIER is None:
        VERIFIER = TokenVerifier()
    return VERIFIER


# ------------------------------------------------------------------
# aiohttp WebSocket handler
# ------------------------------------------------------------------

class WsConn:
    def __init__(self, ws):
        self.ws = ws

    async def send_json(self, data):
        if not self.ws.closed:
            await self.ws.send_str(json.dumps(data))

    async def close(self, code=1000, message=b""):
        if not self.ws.closed:
            await self.ws.close(code=code, message=message)


async def auto_handler(request):
    origin = (request.headers.get("Origin") or "").rstrip("/")
    if ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS:
        raise web.HTTPForbidden(text="Origin not allowed")

    ws = web.WebSocketResponse(heartbeat=15, max_msg_size=MAX_MESSAGE)
    await ws.prepare(request)
    conn = WsConn(ws)

    match = None
    member = None

    async def reject(code, text):
        try:
            await ws.send_str(json.dumps({"type": "error", "message": text}))
        except Exception:
            pass
        await ws.close(code=code, message=text.encode()[:120])

    try:
        try:
            first = await ws.receive_json(timeout=HELLO_TIMEOUT)
        except (asyncio.TimeoutError, ValueError, TypeError):
            await reject(4400, "Expected hello")
            return ws

        if not isinstance(first, dict) or first.get("type") != "hello":
            await reject(4400, "Expected hello")
            return ws
        if first.get("consent") is not True:
            await reject(4403, "Camera sharing not enabled")
            return ws

        try:
            match = canonical_uuid(first.get("match"), "Match")
            opponent = canonical_uuid(first.get("opponent"), "Opponent")
            user = await get_verifier().verify(first.get("token"))
        except AuthError as error:
            await reject(4401, str(error))
            return ws

        if user == opponent:
            await reject(4400, "Opponent must be another player")
            return ws

        member = Member(conn, user, opponent)
        if not await ROOMS.join(match, member):
            member = None
            await reject(4409, "Match room unavailable")
            return ws

        print(f"Auto: joined match {match[:8]} user {user[:8]}")

        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") == "leave":
                await ROOMS.leave(match, member, "finished")
                member = None
                break
            await ROOMS.relay(match, member, data)

    except Exception as error:  # never let one bad message tear down the room silently
        print(f"Auto: handler error {type(error).__name__}: {error}")
    finally:
        if member is not None:
            await ROOMS.leave(match, member, "disconnected")
            print(f"Auto: left match {match[:8]}")
        if not ws.closed:
            await ws.close()
    return ws


async def status(request):
    return web.json_response({
        "service": "Maxlow Auto Pairing Test",
        "status": "online",
        "auth": "autodarts-jwt",
        "rooms": len(ROOMS.rooms),
        "players": sum(len(r) for r in ROOMS.rooms.values()),
    })


def make_app():
    app = web.Application()
    app.router.add_get("/", status)
    app.router.add_get("/ws/auto", auto_handler)
    return app


if __name__ == "__main__":
    print("Maxlow auto pairing server - issuers:", ", ".join(ISSUERS))
    web.run_app(make_app(), host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
