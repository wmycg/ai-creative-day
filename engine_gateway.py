"""Unified submission and playback API for exported Unity, Godot and Unreal games."""
import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, FormData, web
from yarl import URL

ENGINES = ('unity', 'godot', 'unreal')
USER = re.compile(r'[A-Za-z0-9_.:@-]{1,128}')
CHUNK = 1024**2


class Backend:
    def __init__(self, engine, config):
        self.engine = engine
        self.origin = self.validate_origin(config['origin'])
        self.game = self.validate_origin(config['gameOrigin'])
        self.token = config['token']
        if not self.token:
            raise ValueError(f'Missing backend token for {engine}.')

    @staticmethod
    def validate_origin(value):
        origin = URL(value)
        if (not origin.host or origin.user is not None or origin.path != '/' or origin.query or origin.fragment
                or (origin.scheme != 'https' and not (origin.scheme == 'http'
                    and origin.host in ('127.0.0.1', 'localhost', '::1')))):
            raise ValueError('Use HTTPS origins, or HTTP on loopback.')
        return str(origin).rstrip('/')

    def headers(self, identity):
        return {'Authorization': 'Bearer ' + self.token, 'X-Unity-User': identity}

    async def request(self, client, method, path, identity, **kwargs):
        async with client.request(method, self.origin + path, headers=self.headers(identity) | kwargs.pop('headers', {}),
                                  allow_redirects=False, **kwargs) as response:
            body = bytearray()
            async for chunk in response.content.iter_chunked(CHUNK):
                body.extend(chunk)
                if len(body) > 2 * CHUNK:
                    raise web.HTTPBadGateway(text='Backend response exceeds its size limit.')
            if response.status >= 500 or 300 <= response.status < 400:
                raise web.HTTPBadGateway(text='Engine backend unavailable.')
            return response.status, body.decode('utf-8', errors='replace')

    async def submit(self, client, source, name, entry, identity, project):
        if self.engine == 'godot':
            form = FormData()
            form.add_field('file', source, filename=name, content_type='application/zip')
            status, text = await self.request(client, 'POST', '/admin/api/godot/projects', identity, data=form)
        elif self.engine == 'unity':
            status, text = await self.request(client, 'POST', '/api/site/jobs', identity, data=source,
                                              params={'name': name, 'kind': 'web'})
        else:
            status, text = await self.request(client, 'POST', '/api/admin/builds', identity, data=source,
                                              headers={'X-UE-Entry': quote(entry, safe=''), 'X-UE-Project': project})
        if status != 202:
            try:
                failure = json.loads(text)
                text = failure.get('error') or failure.get('message') or text
            except (ValueError, AttributeError):
                pass
            return None, str(text)[:2000] or f'Backend returned HTTP {status}.'
        payload = json.loads(text)
        data = payload.get('job', payload.get('build', payload))
        return data['id'], None

    async def check(self, client, ref, identity):
        status, text = await self.request(client, 'GET', self.job_path(ref), identity)
        if status != 200:
            raise web.HTTPBadGateway(text='Engine backend could not read the job.')
        data = json.loads(text)
        data = data.get('job', data)
        phase = data.get('stage') or data.get('phase') or 'validation'
        state = data['status']
        if state in ('published', 'superseded', 'succeeded'):
            project = data.get('projectId', data.get('game', ref))
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', project):
                raise web.HTTPBadGateway(text='Invalid backend project ID.')
            target = {'unity': f'/play/{project}', 'godot': f'/play/godot/{project}',
                      'unreal': '/play?build=' + quote(ref, safe='')}[self.engine]
            return 'published', 'published', None, self.game + target
        if state == 'failed':
            error = data.get('error') or f'{self.engine} failed at {phase}.'
            return 'failed', phase, error.get('message', str(error)) if isinstance(error, dict) else str(error), None
        if state == 'candidate':
            return 'running', 'review', None, None
        return ('queued' if state == 'queued' else 'running'), phase, None, None

    def job_path(self, ref):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ref):
            raise web.HTTPBadGateway(text='Invalid backend job ID.')
        return {'unity': '/api/site/jobs/', 'godot': '/admin/api/godot/builds/',
                'unreal': '/api/admin/builds/'}[self.engine] + ref


def create_app(root, site_tokens, engines, game_origin, *, max_upload=2 * 1024**3):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    game_origin = Backend.validate_origin(game_origin)
    if not site_tokens or len(set(site_tokens.values())) != len(site_tokens) or any(
        not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', site) or not re.fullmatch(r'[!-~]{24,256}', token)
        for site, token in site_tokens.items()
    ):
        raise ValueError('Configure distinct site tokens of at least 24 characters.')
    backends = {engine: Backend(engine, engines[engine]) for engine in ENGINES}
    if any(backend.token in site_tokens.values() for backend in backends.values()):
        raise ValueError('Backend credentials must be separate from site tokens.')
    db = sqlite3.connect(root / 'gateway.sqlite3')
    db.row_factory = sqlite3.Row
    with db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, site TEXT NOT NULL, owner TEXT NOT NULL, engine TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, project TEXT NOT NULL, ref TEXT, status TEXT NOT NULL,
                stage TEXT NOT NULL, error TEXT, target TEXT);
            CREATE INDEX IF NOT EXISTS jobs_project ON jobs(project);
            UPDATE jobs SET status='failed', error='Submission was interrupted.' WHERE status='uploading';
        ''')
    for pending in root.glob('upload-*.zip'):
        pending.unlink()

    def owner(request):
        header = request.headers.get('Authorization', '').encode()
        for site, token in site_tokens.items():
            if secrets.compare_digest(header, ('Bearer ' + token).encode()):
                user = request.headers.get('X-Unity-User', '')
                if USER.fullmatch(user):
                    return site, user
                raise web.HTTPBadRequest(text='Invalid authenticated user ID.')
        raise web.HTTPUnauthorized(text='Site authorization required.')

    def lookup(job_id, identity):
        found = db.execute('''SELECT jobs.*, projects.engine, projects.site, projects.owner FROM jobs JOIN projects
            ON projects.id=jobs.project WHERE jobs.id=? AND site=? AND owner=?''', (job_id, *identity)).fetchone()
        if not found:
            raise web.HTTPNotFound(text='Job not found.')
        return found

    def view(row):
        play = db.execute("SELECT 1 FROM jobs WHERE project=? AND status='published'", (row['project'],)).fetchone()
        return {'id': row['id'], 'projectId': row['project'], 'engine': row['engine'], 'status': row['status'],
                'stage': row['stage'], 'error': row['error'],
                'playUrl': f"{game_origin}/play/{row['project']}" if play else None}

    def identity_key(identity):
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    async def refresh(row, identity):
        if row['ref'] and row['status'] in ('queued', 'running'):
            result = await backends[row['engine']].check(client, row['ref'], identity_key(identity))
            with db:
                db.execute("UPDATE jobs SET status=?, stage=?, error=?, target=? WHERE id=? AND status IN ('queued','running')",
                           (*result, row['id']))
            return lookup(row['id'], identity)
        return row

    async def submit(request):
        identity = owner(request)
        engine = request.query.get('engine')
        name = request.query.get('name', '')
        entry = request.query.get('entry', '')
        project_id = request.query.get('projectId')
        if engine not in backends or request.query.get('kind', 'prebuilt') != 'prebuilt':
            raise web.HTTPBadRequest(text='Select unity, godot or unreal with kind=prebuilt.')
        if not name.lower().endswith('.zip') or len(name) > 255 or re.search(r'[/\\\x00-\x1f]', name):
            raise web.HTTPBadRequest(text='A ZIP filename is required.')
        if engine == 'unreal' and (not entry or len(entry) > 1024):
            raise web.HTTPBadRequest(text='An Unreal executable path is required.')
        if project_id:
            project = db.execute('SELECT engine FROM projects WHERE id=? AND site=? AND owner=?',
                                 (project_id, *identity)).fetchone()
            if not project:
                raise web.HTTPNotFound(text='Project not found.')
            if project['engine'] != engine:
                raise web.HTTPConflict(text='Cannot change the engine for an existing project.')
        if request.content_length is not None and request.content_length > max_upload:
            raise web.HTTPRequestEntityTooLarge(max_size=max_upload, actual_size=request.content_length)
        job_id = secrets.token_hex(16)
        received = 0
        with tempfile.NamedTemporaryFile(dir=root, prefix='upload-', suffix='.zip', delete=False) as output:
            temporary = Path(output.name)
        try:
            with temporary.open('wb') as output:
                async for chunk in request.content.iter_chunked(CHUNK):
                    received += len(chunk)
                    if received > max_upload:
                        raise web.HTTPRequestEntityTooLarge(max_size=max_upload, actual_size=received)
                    await asyncio.to_thread(output.write, chunk)
            if not received:
                raise web.HTTPBadRequest(text='ZIP is empty.')
            with db:
                if not project_id:
                    project_id = job_id
                    db.execute('INSERT INTO projects VALUES (?,?,?,?)', (project_id, *identity, engine))
                db.execute("INSERT INTO jobs VALUES (?,?,NULL,'uploading','validation',NULL,NULL)", (job_id, project_id))
            try:
                with temporary.open('rb') as source:
                    ref, error = await backends[engine].submit(client, source, name, entry, identity_key(identity), project_id)
            except (ClientError, TimeoutError, ValueError, KeyError, TypeError, web.HTTPBadGateway):
                ref, error = None, 'Engine backend did not confirm the upload.'
            with db:
                db.execute('UPDATE jobs SET ref=?, status=?, error=? WHERE id=?',
                           (ref, 'queued' if ref else 'failed', error, job_id))
            job = view(lookup(job_id, identity))
            return web.json_response({'job': job} if ref else {'job': job, 'error': error}, status=202 if ref else 422)
        finally:
            temporary.unlink(missing_ok=True)

    async def jobs(request):
        identity = owner(request)
        job_id = request.match_info.get('id')
        if not job_id:
            rows = db.execute('''SELECT jobs.id FROM jobs JOIN projects ON projects.id=jobs.project
                WHERE site=? AND owner=? AND status!='uploading' ORDER BY jobs.rowid DESC LIMIT 250''', identity).fetchall()
            return web.json_response({'jobs': [view(lookup(row['id'], identity)) for row in rows]})
        row = lookup(job_id, identity)
        if request.path.endswith('/log'):
            if not row['ref']:
                return web.Response(text=row['error'] or '')
            backend = backends[row['engine']]
            status, log = await backend.request(client, 'GET', backend.job_path(row['ref']) + '/log', identity_key(identity))
            if status != 200:
                raise web.HTTPBadGateway(text='Engine backend could not read the log.')
            return web.Response(text=log)
        return web.json_response({'job': view(await refresh(row, identity))})

    async def play(request):
        project = db.execute('SELECT * FROM projects WHERE id=?', (request.match_info['id'],)).fetchone()
        if project:
            identity = (project['site'], project['owner'])
            rows = db.execute('''SELECT id FROM jobs WHERE project=? AND status IN ('queued','running','published')
                ORDER BY rowid DESC''', (project['id'],)).fetchall()
            for row in rows:
                try:
                    job = await refresh(lookup(row['id'], identity), identity)
                except (ClientError, TimeoutError, web.HTTPBadGateway):
                    continue
                if job['target']:
                    return web.Response(status=302, headers={'Location': job['target']})
        raise web.HTTPNotFound(text='No published game.')

    @web.middleware
    async def response_headers(request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as error:
            if request.path.startswith('/api/'):
                response = web.json_response({'error': error.text}, status=error.status)
            else:
                response = web.Response(status=error.status, text=error.text)
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
            response = web.json_response({'error': 'Engine backend unavailable.'}, status=502)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    async def setup(app):
        nonlocal client
        async with ClientSession(timeout=ClientTimeout(total=None, connect=10, sock_read=180),
                                 cookie_jar=DummyCookieJar(), trust_env=False) as client:
            with closing(db):
                yield

    client = None
    app = web.Application(middlewares=[response_headers])
    app.cleanup_ctx.append(setup)
    app.router.add_post('/api/v1/jobs', submit)
    app.router.add_get('/api/v1/jobs', jobs)
    app.router.add_get(r'/api/v1/jobs/{id:[a-f0-9]{32}}', jobs)
    app.router.add_get(r'/api/v1/jobs/{id:[a-f0-9]{32}}/log', jobs)
    app.router.add_get(r'/play/{id:[a-f0-9]{32}}', play)
    return app


if __name__ == '__main__':
    port = int(os.environ.get('ENGINE_GATEWAY_PORT', '8791'))
    web.run_app(create_app(os.environ.get('ENGINE_GATEWAY_ROOT', '.data/gateway'),
                           json.loads(os.environ['ENGINE_SITE_TOKENS']), json.loads(os.environ['ENGINE_BACKENDS']),
                           os.environ.get('ENGINE_GAME_ORIGIN', f'http://127.0.0.1:{port}')),
                host='127.0.0.1', port=port)
