import asyncio
import os
from aiohttp import web
import hmac
import uuid

auto_rooms = {}

async def auto_handler(request):
    secret = os.environ.get('MAXLOW_AUTO_TEST_KEY', '')
    if len(secret) < 32:
        raise web.HTTPServiceUnavailable(text='Private test disabled')
    ws = web.WebSocketResponse(heartbeat=15, max_msg_size=131072)
    await ws.prepare(request)
    room = None
    player = None
    session = uuid.uuid4().hex
    try:
        first = await ws.receive_json(timeout=10)
        key = first.get('key', '')
        if not isinstance(key, str) or not hmac.compare_digest(key.encode(), secret.encode()):
            await ws.close(code=1008, message=b'Unauthorized')
            return ws
        match = str(uuid.UUID(first['match']))
        player = str(uuid.UUID(first['player']))
        opponent = str(uuid.UUID(first['opponent']))
        if player == opponent or first.get('consent') is not True:
            await ws.close(code=1008)
            return ws
        room = auto_rooms.setdefault(match, {})
        if player in room or len(room) >= 2:
            await ws.close(code=1008, message=b'Room occupied')
            return ws
        room[player] = (ws, opponent, session)
        await ws.send_json({'type':'waiting','id':session})
        peer = room.get(opponent)
        if peer and peer[1] == player:
            await peer[0].send_json({'type':'paired','peer':session,'initiator':False})
            await ws.send_json({'type':'paired','peer':peer[2],'initiator':True})
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            kind = data.get('type')
            if kind == 'leave':
                break
            peer = room.get(opponent)
            if kind in ('offer','answer','ice') and peer and peer[1] == player and data.get('target') == peer[2]:
                await peer[0].send_json({**data,'from':session,'target':peer[2]})
    except (ValueError, KeyError, TypeError, AttributeError, asyncio.TimeoutError, ConnectionError):
        pass
    finally:
        if room is not None and player in room and room[player][0] is ws:
            room.pop(player)
            for peer in list(room.values()):
                if not peer[0].closed:
                    await peer[0].close(code=1000, message=b'Peer left')
            if not room:
                auto_rooms.pop(match, None)
        await ws.close()
    return ws

async def status(request):
    return web.json_response({'service':'Maxlow Auto Pairing Test','status':'online','enabled':len(os.environ.get('MAXLOW_AUTO_TEST_KEY','')) >= 32})

app = web.Application()
app.router.add_get('/', status)
app.router.add_get('/ws/auto', auto_handler)
if __name__ == '__main__':
    web.run_app(app, host='0.0.0.0', port=int(os.environ.get('PORT',8000)))
