import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path, PurePosixPath

from aiohttp import WSMsgType, web

from .state import State

WEB = Path(__file__).with_name('web')
MIB = 1024 * 1024


def create_app(root, admin_token, node_tokens, *, turn_urls=(), turn_secret='',
               force_relay=False, epic_sdk=None, player_sdk=None, clock=time.time):
    if not isinstance(admin_token, str) or not admin_token or not isinstance(node_tokens, dict):
        raise ValueError('configure admin and node tokens')
    credentials = [admin_token]
    for node, config in node_tokens.items():
        if not re.fullmatch(r'[\w.-]{1,80}', node) or config['role'] not in ('build', 'gpu') or not config['token']:
            raise ValueError('invalid node configuration')
        credentials.append(config['token'])
    if len(set(credentials)) != len(credentials):
        raise ValueError('credentials must be distinct')
    if (turn_urls and not turn_secret) or (force_relay and not turn_urls):
        raise ValueError('configure TURN URLs and shared secret together')
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    state = State(root / 'state.sqlite3', clock=clock)
    tunnels = {}
    signing_key = hashlib.sha256(('ue-session:' + admin_token).encode()).digest()

    def same(a, b):
        return hmac.compare_digest(a.encode(), b.encode())

    def bearer(request):
        header = request.headers.get('Authorization', '')
        return header[7:] if header.startswith('Bearer ') else ''

    def admin(request):
        if not same(bearer(request), admin_token):
            raise web.HTTPUnauthorized(text='需要管理员凭据')

    def node(request, role):
        token = bearer(request)
        for name, config in node_tokens.items():
            if config['role'] == role and same(token, config['token']):
                return name
        raise web.HTTPUnauthorized(text='节点凭据无效')

    def token_for(sid):
        return hmac.new(signing_key, sid.encode(), 'sha256').hexdigest()

    def session_auth(sid, token):
        if not same(token, token_for(sid)):
            raise web.HTTPUnauthorized(text='试玩凭据无效')

    async def payload(request):
        try:
            result = await request.json()
        except (ValueError, UnicodeError) as exc:
            raise web.HTTPBadRequest(text='无效 JSON') from exc
        if not isinstance(result, dict):
            raise web.HTTPBadRequest(text='需要 JSON 对象')
        return result

    def locate(request):
        return request.match_info['id']

    def find_build(bid):
        build = state.build(bid)
        if not build:
            raise web.HTTPNotFound(text='构建不存在')
        return build

    def job(request):
        sid = locate(request)
        result = state.session(sid)
        if not result:
            raise web.HTTPNotFound(text='会话不存在')
        return result

    def blob(bid, name):
        return root / bid / name

    def send_file(path, content_type=None):
        if not path.is_file():
            raise web.HTTPNotFound(text='文件不存在或未配置')
        return web.FileResponse(path, headers={'Content-Type': content_type} if content_type else None)

    async def receive(request, target, limit, expected=None):
        digest = hashlib.sha256()
        temp = target.with_name('.' + secrets.token_hex(16))
        size = 0
        try:
            with temp.open('xb') as output:
                async for part in request.content.iter_chunked(MIB):
                    size += len(part)
                    if size > limit:
                        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
                    digest.update(part)
                    await asyncio.to_thread(output.write, part)
            if size == 0 and expected != 'log':
                raise web.HTTPBadRequest(text='文件为空')
            return temp, digest.hexdigest()
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

    @web.middleware
    async def errors(request, handler):
        try:
            response = await handler(request)
        except ValueError as exc:
            response = web.Response(status=409, text=str(exc) or '状态冲突')
        except web.HTTPException as exc:
            response = exc
        if not response.prepared:
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Referrer-Policy'] = 'no-referrer'
            response.headers['X-Content-Type-Options'] = 'nosniff'
            response.headers['X-Frame-Options'] = 'DENY'
        return response

    app = web.Application(middlewares=[errors], client_max_size=MIB)

    async def ui(request):
        name = {'/': 'play.html', '/play': 'play.html', '/admin': 'admin.html'}[request.path]
        return send_file(WEB / name, 'text/html; charset=utf-8')

    async def sdk(request):
        path = (player_sdk or WEB / 'player-sdk.js') if request.path == '/player-sdk.js' else epic_sdk
        if not path:
            raise web.HTTPServiceUnavailable(text='尚未配置匹配的 Epic 播放器包')
        return send_file(Path(path), 'text/javascript; charset=utf-8')

    async def builds(request):
        admin(request)
        if request.method == 'GET':
            return web.json_response({'builds': state.list_builds()})
        bid = secrets.token_hex(16)
        directory = root / bid
        directory.mkdir()
        try:
            temp, _ = await receive(request, directory / 'source.zip', 8 * 1024 * MIB)
            temp.replace(directory / 'source.zip')
            state.create(bid)
        except BaseException:
            (directory / 'source.zip').unlink(missing_ok=True)
            directory.rmdir()
            raise
        return web.json_response({'id': bid}, status=202)

    async def log(request):
        admin(request)
        build = find_build(locate(request))
        return send_file(blob(build['id'], 'build.log'), 'text/plain; charset=utf-8')

    async def enqueue(request):
        bid = request.match_info.get('id')
        if bid:
            admin(request)
        session = state.enqueue(bid)
        return web.json_response({'id': session['id'], 'token': token_for(session['id'])}, status=202)

    async def play(request):
        sid = locate(request)
        session_auth(sid, bearer(request))
        job(request)
        if request.method == 'DELETE':
            state.end(sid)
            return web.Response(status=204)
        session = job(request)
        if session['status'] == 'ready' and tunnels.get(sid, {}).get('viewing'):
            try:
                state.touch(sid)
            except ValueError:
                pass
            session = job(request)
        return web.json_response({key: session[key] for key in ('status', 'position') if key in session})

    async def confirm(request):
        admin(request)
        data = await payload(request)
        sid = locate(request)
        token = data.get('token')
        if not isinstance(token, str):
            raise web.HTTPBadRequest(text='缺少会话凭据')
        session_auth(sid, token)
        frames = data.get('frames')
        if type(frames) is not int or frames < 2 or sid not in tunnels or not tunnels[sid]['viewing']:
            raise web.HTTPConflict(text='需在当前串流会话验证视频和交互')
        state.confirm(sid)
        return web.json_response({'ok': True})

    async def claim(request):
        role = request.match_info['role']
        name = node(request, role)
        return web.json_response({'job': (state.claim_build if role == 'build' else state.claim_gpu)(name)})

    async def build_node(request):
        name = node(request, 'build')
        bid, action = locate(request), request.match_info['action']
        if request.method == 'GET' and action == 'source':
            state.validate_build(name, bid, request.query.get('lease'))
            return send_file(blob(bid, 'source.zip'), 'application/zip')
        if request.method == 'PUT' and action in ('artifact', 'log'):
            lease = request.query.get('lease')
            state.validate_build(name, bid, lease)
            target = blob(bid, 'build.log' if action == 'log' else 'artifact.zip')
            temp, sha = await receive(request, target, 32 * 1024 * MIB if action == 'artifact' else 128 * MIB, action)
            try:
                state.validate_build(name, bid, lease)
                if action == 'artifact':
                    checksum = target.with_suffix('.sha256')
                    checksum.unlink(missing_ok=True)
                    temp.replace(target)
                    checksum.write_text(sha, encoding='ascii')
                else:
                    temp.replace(target)
                return web.json_response({'sha256': sha})
            finally:
                temp.unlink(missing_ok=True)
        if request.method != 'POST' or action not in ('heartbeat', 'finish'):
            raise web.HTTPNotFound()
        data = await payload(request)
        lease = data.get('lease')
        state.validate_build(name, bid, lease)
        if action == 'heartbeat':
            state.build_heartbeat(name, bid, lease)
        else:
            success, phase, entry, sha = (data.get(k) for k in ('success', 'phase', 'entry', 'sha256'))
            if type(success) is not bool or not isinstance(phase, str) or not 1 <= len(phase) <= 100:
                raise web.HTTPBadRequest(text='无效构建结果')
            if success:
                checksum = blob(bid, 'artifact.sha256')
                if (not isinstance(entry, str) or not entry.lower().endswith('.exe') or '\\' in entry
                    or ':' in entry or PurePosixPath(entry).is_absolute() or '..' in PurePosixPath(entry).parts
                    or not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha)
                    or not checksum.is_file() or sha != checksum.read_text(encoding='ascii')):
                    raise web.HTTPConflict(text='Win64 产物入口或摘要无效')
            state.finish_build(name, bid, lease, success, phase, entry, sha)
        return web.json_response({'ok': True})

    def validate_gpu(request, name, lease, statuses):
        session = job(request)
        if session['node'] != name or not lease or session['lease'] != lease or session['status'] not in statuses:
            raise web.HTTPConflict(text='GPU 租约不匹配')
        return session

    async def gpu_node(request):
        name = node(request, 'gpu')
        sid, action = locate(request), request.match_info['action']
        if request.method == 'GET' and action == 'artifact':
            session = validate_gpu(request, name, request.query.get('lease'), {'starting', 'ready'})
            return send_file(blob(session['build_id'], 'artifact.zip'), 'application/zip')
        if request.method != 'POST' or action not in ('heartbeat', 'ready', 'clean'):
            raise web.HTTPNotFound()
        data = await payload(request)
        lease = data.get('lease')
        validate_gpu(request, name, lease, {'starting', 'ready', 'cleanup'})
        if action == 'heartbeat':
            state.gpu_heartbeat(name, sid, lease)
        elif action == 'ready':
            state.gpu_ready(name, sid, lease)
        else:
            if type(data.get('ok')) is not bool:
                raise web.HTTPBadRequest(text='缺少清理结果')
            state.gpu_clean(name, sid, lease, data['ok'])
        return web.json_response({'ok': True, 'status': job(request)['status']})

    def ice_servers(sid):
        if not turn_urls:
            return []
        username = f'{int(clock()) + 3600}:{sid}'
        password = base64.b64encode(hmac.new(turn_secret.encode(), username.encode(), 'sha1').digest()).decode()
        return [{'urls': list(turn_urls), 'username': username, 'credential': password}]

    async def tunnel(request):
        name = node(request, 'gpu')
        sid, lease = locate(request), request.query.get('lease')
        validate_gpu(request, name, lease, {'starting', 'ready'})
        if sid in tunnels:
            raise web.HTTPConflict(text='隧道已存在')
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=MIB)
        slot = {'ws': ws, 'viewing': False, 'player': None, 'lease': lease}
        tunnels[sid] = slot
        try:
            await ws.prepare(request)
            async for msg in ws:
                player = slot['player']
                if msg.type != WSMsgType.TEXT or not player or player.closed:
                    break
                try:
                    packet = json.loads(msg.data)
                except ValueError:
                    break
                if not isinstance(packet, dict):
                    break
                if packet.get('type') == 'config' and turn_urls:
                    options = packet.get('peerConnectionOptions')
                    options = options if isinstance(options, dict) else {}
                    options['iceServers'] = ice_servers(sid)
                    if force_relay:
                        options['iceTransportPolicy'] = 'relay'
                    packet['peerConnectionOptions'] = options
                await player.send_str(json.dumps(packet))
        finally:
            tunnels.pop(sid, None)
            if slot['player'] and not slot['player'].closed:
                await slot['player'].close(code=1012)
        return ws

    async def signal(request):
        sid = locate(request)
        session_auth(sid, request.query.get('token', ''))
        if request.headers.get('Origin') not in {f'{scheme}://{request.host}' for scheme in ('http', 'https')}:
            raise web.HTTPForbidden(text='禁止跨站信令')
        session = job(request)
        slot = tunnels.get(sid)
        if session['status'] != 'ready' or not slot or slot['ws'].closed or slot['lease'] != session['lease']:
            raise web.HTTPServiceUnavailable(text='信令尚未就绪')
        if slot['viewing']:
            raise web.HTTPConflict(text='会话正在播放')
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=MIB)
        slot.update(viewing=True, player=ws)
        try:
            await ws.prepare(request)
            await slot['ws'].send_json({'play': True, 'iceServers': ice_servers(sid)})
            async for msg in ws:
                if msg.type != WSMsgType.TEXT or slot['ws'].closed or job(request)['status'] != 'ready':
                    break
                await slot['ws'].send_str(msg.data)
        finally:
            await slot['ws'].close()
        return ws

    async def supervise(_):
        async def watch():
            while True:
                await asyncio.sleep(2)
                for sid, slot in tuple(tunnels.items()):
                    session = state.session(sid)
                    if not session or session['status'] not in ('ready', 'starting'):
                        await slot['ws'].close()
        task = asyncio.create_task(watch())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def close_ws(_):
        await asyncio.gather(*(slot['ws'].close() for slot in tuple(tunnels.values())), return_exceptions=True)

    app.cleanup_ctx.append(supervise)
    app.on_shutdown.append(close_ws)
    for route in ('/', '/play', '/admin'):
        app.router.add_get(route, ui)
    for route in ('/player-sdk.js', '/epic-sdk.js'):
        app.router.add_get(route, sdk)
    app.router.add_get('/api/admin/builds', builds, allow_head=False)
    app.router.add_post('/api/admin/builds', builds)
    app.router.add_get('/api/admin/builds/{id}/log', log)
    app.router.add_post('/api/admin/builds/{id}/smoke', enqueue)
    app.router.add_post('/api/admin/smoke/{id}/confirm', confirm)
    app.router.add_post('/api/play', enqueue)
    app.router.add_get('/api/play/{id}', play)
    app.router.add_delete('/api/play/{id}', play)
    app.router.add_post('/node/{role:build|gpu}/claim', claim)
    app.router.add_get('/node/gpu/{id}/tunnel', tunnel)
    app.router.add_route('*', '/node/build/{id}/{action}', build_node)
    app.router.add_route('*', '/node/gpu/{id}/{action}', gpu_node)
    app.router.add_get('/signal/{id}', signal)
    return app


def main():
    app = create_app(
        os.environ.get('UE_DATA', 'ue-data'), os.environ['UE_ADMIN_TOKEN'],
        json.loads(os.environ['UE_NODE_TOKENS']),
        turn_urls=tuple(filter(None, os.environ.get('UE_TURN_URLS', '').split(','))),
        turn_secret=os.environ.get('UE_TURN_SECRET', ''),
        force_relay=os.environ.get('UE_FORCE_RELAY') == '1',
        epic_sdk=os.environ.get('UE_EPIC_SDK'), player_sdk=os.environ.get('UE_PLAYER_SDK'),
    )
    # TLS terminates at the reverse proxy. Do not log query strings containing session tokens.
    web.run_app(app, host=os.environ.get('UE_BIND', '127.0.0.1'),
                port=int(os.environ.get('UE_PORT', '8080')), access_log=None)


if __name__ == '__main__':
    main()
