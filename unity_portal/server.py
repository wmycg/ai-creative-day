import argparse
from contextlib import suppress
import hashlib
import datetime as dt
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .archive import ArchiveError, extract_web, inspect_project
from .build import append_log, send_asset, smoke_test

SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,47}')
LOGS = ('platform.log', 'worker.log', 'guest.log', 'editor.log')
WORKER_FILES = {**dict.fromkeys(LOGS[1:], 256 * 1024**2), 'build.zip': 25 * 1024**3}
FAILURE_STAGES = {'archive', 'version', 'worker', 'license', 'packages', 'import', 'scenes', 'build', 'artifact'}
MAX_ATTEMPTS = 3


def receive_file(target, stream, remaining):
    temporary = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.part')
    try:
        with temporary.open('xb') as output:
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise OSError('Upload ended before all bytes arrived.')
                output.write(chunk)
                remaining -= len(chunk)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class LeaseExpired(ValueError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Portal:
    def __init__(self, root, token, game_origin, max_mib, worker_token, *, site_tokens=None,
                 startup_check=smoke_test, lease_seconds=120):
        self.token = token.encode('utf-8')
        self.worker_token = worker_token.encode('utf-8') if worker_token else None
        self.site_tokens = {site: value.encode('ascii') for site, value in (site_tokens or {}).items()}
        self.game_origin = game_origin
        self.max_mib = max_mib
        self.startup_check = startup_check
        self.lease_seconds = lease_seconds
        self.jobs_dir = root / 'jobs'
        self.releases = root / 'published'
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.releases.mkdir(parents=True, exist_ok=True)
        self.cv = threading.Condition()
        self.db = sqlite3.connect(root / 'portal.sqlite3', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, game TEXT NOT NULL, name TEXT NOT NULL, version TEXT,
                status TEXT NOT NULL, stage TEXT NOT NULL, error TEXT, createdAt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS active (game TEXT PRIMARY KEY, id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS site_jobs (
                id TEXT PRIMARY KEY REFERENCES jobs(id), site TEXT NOT NULL, owner TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS site_jobs_owner ON site_jobs(site, owner);
            CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY REFERENCES jobs(id), attempt INTEGER NOT NULL,
                token TEXT NOT NULL, expires REAL NOT NULL, accepted INTEGER NOT NULL DEFAULT 0);
            UPDATE jobs SET status='failed', error='Service stopped while this job was in progress.'
                WHERE status='uploading' OR (status='running' AND id NOT IN (SELECT id FROM claims));
        ''')
        self._clean_attempts()
        self.stopping = False
        self.publisher = threading.Thread(target=self._work, name='unity-publisher')
        self.publisher.start()

    def close(self):
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        self.publisher.join()
        self.db.close()

    def list_jobs(self, job_id=None, *, owner=None):
        with self.cv:
            query = 'SELECT jobs.*, active.id AS activeBuildId FROM jobs LEFT JOIN active USING(game)'
            args = []
            if owner is not None:
                query += ' JOIN site_jobs ON site_jobs.id=jobs.id WHERE site=? AND owner=?'
                args.extend(owner)
            else:
                query += ' WHERE 1=1'
            if job_id:
                query += ' AND jobs.id=?'
                args.append(job_id)
            else:
                query += " AND jobs.status!='uploading' ORDER BY jobs.rowid DESC LIMIT 250"
            return [{**dict(row), 'playUrl': f'{self.game_origin}/play/{row["game"]}'}
                    for row in self.db.execute(query, args)]

    def active(self, game):
        with self.cv:
            row = self.db.execute('SELECT id FROM active WHERE game=?', (game,)).fetchone()
            return row[0] if row else None

    def is_release(self, game, job_id):
        with self.cv:
            return self.db.execute('''SELECT 1 FROM jobs WHERE game=? AND id=?
                AND status IN ('published', 'superseded')''', (game, job_id)).fetchone() is not None

    def _set(self, job_id, status, stage, error=None, version=None):
        with self.cv, self.db:
            self.db.execute('UPDATE jobs SET status=?,stage=?,error=?,version=COALESCE(?,version) WHERE id=?',
                            (status, stage, error, version, job_id))

    def upload(self, game, filename, stream, remaining, *, owner=None, kind='project'):
        job_id = uuid.uuid4().hex
        if owner is not None and game is None:
            game = job_id
        directory = self.jobs_dir / job_id
        directory.mkdir()
        with self.cv, self.db:
            self.db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)',
                            (job_id, game, filename, None, 'uploading', 'archive', None, now()))
            if owner is not None:
                self.db.execute('INSERT INTO site_jobs VALUES (?,?,?)', (job_id, *owner))
        if kind == 'web':
            return self._upload_web(job_id, directory, stream, remaining)
        source = directory / 'source.zip'
        try:
            receive_file(source, stream, remaining).rename(source)
            if not self.worker_token:
                source.unlink()
                raise ArchiveError('worker', 'Original-project builds are disabled. Submit an exported Unity Web ZIP.')
            info = inspect_project(source)
            append_log(directory, f'ZIP accepted. Unity {info.version}.')
        except (ArchiveError, OSError) as error:
            stage = getattr(error, 'stage', 'archive')
            append_log(directory, str(error))
            self._set(job_id, 'failed', stage, str(error)[:4000])
            return self.list_jobs(job_id)[0]
        with self.cv:
            self._set(job_id, 'queued', 'queued', version=info.version)
            return self.list_jobs(job_id)[0]

    def _upload_web(self, job_id, directory, stream, remaining):
        try:
            artifact = directory / 'attempt-0' / 'build.zip'
            artifact.parent.mkdir()
            receive_file(artifact, stream, remaining).rename(artifact)
            append_log(directory, 'Unity Web ZIP received. Awaiting validation.')
        except OSError as error:
            self._set(job_id, 'failed', 'archive', str(error)[:4000])
            return self.list_jobs(job_id)[0]
        with self.cv, self.db:
            # Attempt zero comes from a direct upload and never has a Worker lease.
            self.db.execute('INSERT INTO claims VALUES (?, 0, ?, 0, 1)', (job_id, ''))
            self.db.execute("UPDATE jobs SET status='running', stage='artifact' WHERE id=?", (job_id,))
            self.cv.notify()
            return self.list_jobs(job_id)[0]

    def _clean_attempts(self):
        live = {row['id']: row['attempt'] for row in self.db.execute('''
            SELECT claims.id, attempt FROM claims JOIN jobs USING(id)
            WHERE status='running' OR (status IN ('published','superseded') AND id IN (SELECT id FROM site_jobs))
        ''')}
        for directory in self.jobs_dir.iterdir():
            if not directory.is_dir():
                continue
            for path in directory.glob('.source.zip.*.part'):
                path.unlink(missing_ok=True)
            for attempt in directory.glob('attempt-*'):
                for path in attempt.glob('.*.part'):
                    path.unlink(missing_ok=True)
                if attempt.name != f'attempt-{live.get(directory.name)}':
                    (attempt / 'build.zip').unlink(missing_ok=True)
                    shutil.rmtree(attempt / 'web', ignore_errors=True)

    def claim(self):
        with self.cv, self.db:
            current = time.time()
            self.db.execute('''UPDATE jobs SET status='failed', stage='worker', error='Worker lease attempts exhausted.'
                WHERE status='running' AND id IN (
                    SELECT id FROM claims WHERE accepted=0 AND expires<=? AND attempt>=?)''', (current, MAX_ATTEMPTS))
            job = self.db.execute('''SELECT jobs.id, version, COALESCE(attempt, 0) AS attempt
                FROM jobs LEFT JOIN claims USING(id)
                WHERE status='queued' OR (status='running' AND accepted=0 AND expires<=?)
                ORDER BY jobs.rowid LIMIT 1''', (current,)).fetchone()
            if not job:
                return None
            attempt = job['attempt'] + 1
            directory = self.jobs_dir / job['id']
            (directory / f'attempt-{attempt}').mkdir(exist_ok=True)
            if attempt > 1:
                with suppress(OSError):
                    (directory / f'attempt-{attempt - 1}' / 'build.zip').unlink(missing_ok=True)
            token = secrets.token_urlsafe(32)
            self.db.execute('INSERT OR REPLACE INTO claims VALUES (?, ?, ?, ?, 0)',
                            (job['id'], attempt, self._digest(token), current + self.lease_seconds))
            self.db.execute("UPDATE jobs SET status='running', stage='worker', error=NULL WHERE id=?", (job['id'],))
            append_log(directory, f'[{now()}] Worker claimed attempt {attempt}.')
            return {'id': job['id'], 'version': job['version'], 'leaseToken': token,
                    'heartbeatSeconds': max(1, self.lease_seconds // 4)}

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def _claim(self, job_id, token, accepted=False):
        claim = self.db.execute('SELECT claims.*, status FROM claims JOIN jobs USING(id) WHERE id=?', (job_id,)).fetchone()
        if claim and secrets.compare_digest(claim['token'], self._digest(token)):
            if claim['accepted'] and accepted:
                return claim
            if not claim['accepted'] and claim['status'] == 'running' and claim['expires'] > time.time():
                return claim
        raise LeaseExpired('Worker lease is no longer active.')

    def heartbeat(self, job_id, token):
        with self.cv, self.db:
            self._claim(job_id, token)
            self.db.execute('UPDATE claims SET expires=? WHERE id=?', (time.time() + self.lease_seconds, job_id))

    def source(self, job_id, token):
        with self.cv:
            self._claim(job_id, token)
            return (self.jobs_dir / job_id / 'source.zip').open('rb')

    def store_result_file(self, job_id, token, name, stream, size):
        with self.cv:
            claim = self._claim(job_id, token)
            target = self.jobs_dir / job_id / f'attempt-{claim["attempt"]}' / name
        temporary = receive_file(target, stream, size)
        try:
            with self.cv:
                self._claim(job_id, token)
                temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

    def complete(self, job_id, token, report):
        with self.cv, self.db:
            claim = self._claim(job_id, token, accepted=True)
            if claim['accepted']:
                return
            directory = self.jobs_dir / job_id / f'attempt-{claim["attempt"]}'
            if report['ok']:
                if not (directory / 'build.zip').is_file():
                    raise ValueError('Upload build.zip before reporting success.')
                status, stage, error = 'running', 'artifact', None
            else:
                status, stage, error = 'failed', report['stage'], report['error']
                (directory / 'build.zip').unlink(missing_ok=True)
                append_log(self.jobs_dir / job_id, f'Failed [{stage}]: {error}')
            self.db.execute('UPDATE claims SET accepted=1 WHERE id=?', (job_id,))
            self.db.execute('UPDATE jobs SET status=?, stage=?, error=? WHERE id=?', (status, stage, error, job_id))
            self.cv.notify()

    def _next_release(self):
        return self.db.execute('''SELECT jobs.id, game, attempt FROM jobs JOIN claims USING(id)
            WHERE status='running' AND accepted=1 ORDER BY jobs.rowid LIMIT 1''').fetchone()

    def _advance(self, job_id, stage):
        self._set(job_id, 'running', stage)
        append_log(self.jobs_dir / job_id, f'[{now()}] phase={stage}')

    def _work(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.stopping or self._next_release())
                if self.stopping:
                    return
                job = self._next_release()
            job_id = job['id']
            directory = self.jobs_dir / job_id
            attempt = directory / f'attempt-{job["attempt"]}'
            web = attempt / 'web'
            stage = 'artifact'
            try:
                target = self.releases / job['game'] / job_id
                if not target.is_dir():
                    self._advance(job_id, stage)
                    shutil.rmtree(web, ignore_errors=True)
                    extract_web(attempt / 'build.zip', web, unity_export=job['attempt'] == 0)
                    stage = 'startup'
                    self._advance(job_id, stage)
                    if job['attempt'] == 0:
                        self.startup_check(web, unity_export=True)
                    else:
                        self.startup_check(web)
                stage = 'publish'
                self._advance(job_id, stage)
                self._publish(job, web)
            except Exception as error:
                stage = getattr(error, 'stage', stage)
                self._set(job_id, 'failed', stage, str(error)[:4000])
                append_log(directory, f'Failed [{stage}]: {error}')
            finally:
                with self.cv:
                    keep = self.db.execute('''SELECT 1 FROM site_jobs JOIN jobs USING(id)
                        WHERE id=? AND status IN ('published','superseded')''', (job_id,)).fetchone()
                if not keep:
                    with suppress(OSError):
                        (attempt / 'build.zip').unlink(missing_ok=True)
                shutil.rmtree(web, ignore_errors=True)

    def _publish(self, job, web):
        game, job_id = job['game'], job['id']
        target = self.releases / game / job_id
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            web.rename(target)
        with self.cv, self.db:
            newer = self.db.execute('''SELECT 1 FROM active JOIN jobs ON jobs.id=active.id
                WHERE active.game=? AND jobs.rowid > (SELECT rowid FROM jobs WHERE id=?)''', (game, job_id)).fetchone()
            if newer:
                self.db.execute("UPDATE jobs SET status='superseded',stage='published' WHERE id=?", (job_id,))
                return
            self.db.execute("UPDATE jobs SET status='superseded' WHERE id=(SELECT id FROM active WHERE game=?)", (game,))
            self.db.execute('INSERT INTO active VALUES (?,?) ON CONFLICT(game) DO UPDATE SET id=excluded.id', (game, job_id))
            self.db.execute("UPDATE jobs SET status='published',stage='published' WHERE id=?", (job_id,))

    def read_log(self, job_id, download):
        limit = 16 * 1024**2 if download else 64 * 1024
        sections = []
        with self.cv:
            claim = self.db.execute('SELECT attempt FROM claims WHERE id=?', (job_id,)).fetchone()
        directory = self.jobs_dir / job_id
        paths = [directory / name for name in LOGS]
        if claim:
            paths = [paths[0], *(directory / f'attempt-{claim["attempt"]}' / name for name in LOGS[1:])]
        for path in paths:
            name = path.name
            if path.is_file():
                with path.open('rb') as stream:
                    size = path.stat().st_size
                    stream.seek(max(0, size - limit))
                    data = stream.read(limit)
                sections.append(f'--- {name} ---\n' + ('[Earlier output omitted]\n' if size > limit else '')
                                + data.decode('utf-8-sig', errors='replace'))
        return '\n\n'.join(sections).encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    portal = None

    def reply(self, status, payload, content_type='application/json; charset=utf-8', **headers):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for name, value in headers.items():
            self.send_header(name.replace('_', '-'), value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def log_message(self, *_args):
        pass


class AdminHandler(Handler):
    def authorized(self):
        got = self.headers.get('Authorization', '').encode('utf-8')
        if not secrets.compare_digest(got, b'Bearer ' + self.portal.token):
            self.reply(401, {'error': 'Admin authorization required.'}, WWW_Authenticate='Bearer')
            return False
        return True

    def do_GET(self):
        request = urlsplit(self.path)
        if request.path in ('/', '/admin', '/admin/'):
            nonce = secrets.token_urlsafe(24)
            data = Path(__file__).with_name('admin.html').read_bytes().replace(b'{{SCRIPT_NONCE}}', nonce.encode('ascii'))
            self.reply(200, data, 'text/html; charset=utf-8', Content_Security_Policy=(
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"))
            return
        if request.path == '/api/jobs':
            if self.authorized():
                self.reply(200, {'jobs': self.portal.list_jobs(), 'maxUploadMiB': self.portal.max_mib})
            return
        match = re.fullmatch(r'/api/jobs/([a-f0-9]{32})/log', request.path)
        if match:
            if not self.authorized():
                return
            if self.portal.list_jobs(match[1]):
                download = parse_qs(request.query).get('download') == ['1']
                headers = {'Content_Disposition': f'attachment; filename="unity-{match[1]}.log"'} if download else {}
                self.reply(200, self.portal.read_log(match[1], download), 'text/plain; charset=utf-8', **headers)
                return
        self.reply(404, {'error': 'Not found.'})

    def do_POST(self):
        request = urlsplit(self.path)
        if request.path != '/api/jobs':
            self.reply(404, {'error': 'Not found.'})
            return
        if not self.authorized():
            return
        if not self.portal.worker_token:
            self.reply(503, {'error': 'Original-project builds are disabled.'})
            return
        query = parse_qs(request.query)
        game, name = (query.get(key, [''])[0] for key in ('game', 'name'))
        if not SLUG.fullmatch(game) or not name.lower().endswith('.zip') or len(name) > 255:
            self.reply(400, {'error': 'A valid game slug and .zip filename are required.'})
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            size = 0
        if self.headers.get('Transfer-Encoding') or size <= 0:
            self.reply(411, {'error': 'A fixed nonzero Content-Length is required.'})
            return
        if size > self.portal.max_mib * 1024**2:
            self.reply(413, {'error': f'ZIP exceeds the {self.portal.max_mib} MiB upload limit.'})
            return
        self.connection.settimeout(60)
        job = self.portal.upload(game, name, self.rfile, size)
        if job['status'] == 'failed':
            self.reply(422, {'job': job, 'error': job['error']})
        else:
            self.reply(202, {'job': job})

    do_HEAD = do_GET


class SiteHandler(Handler):
    def identity(self):
        got = self.headers.get('Authorization', '').encode('utf-8')
        for site, token in self.portal.site_tokens.items():
            if secrets.compare_digest(got, b'Bearer ' + token):
                user = self.headers.get('X-Unity-User', '')
                if re.fullmatch(r'[A-Za-z0-9_.:@-]{1,128}', user):
                    return site, user
                self.reply(400, {'error': 'A valid authenticated X-Unity-User is required.'})
                return None
        self.reply(401, {'error': 'Site authorization required.'}, WWW_Authenticate='Bearer')
        return None

    @staticmethod
    def public_job(job):
        return {**job, 'playUrl': job['playUrl'] if job['activeBuildId'] else None}

    def do_POST(self):
        request = urlsplit(self.path)
        if request.path != '/api/site/jobs':
            self.reply(404, {'error': 'Not found.'})
            return
        owner = self.identity()
        if owner is None:
            return
        query = parse_qs(request.query, keep_blank_values=True)
        kind = query.get('kind', ['project'])
        if kind not in (['project'], ['web']):
            self.reply(400, {'error': 'Expected kind=project or kind=web.'})
            return
        name = query.get('name', [''])[0]
        if not name.lower().endswith('.zip') or len(name) > 255 or '/' in name or '\\' in name:
            self.reply(400, {'error': 'A ZIP filename is required.'})
            return
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') or len(lengths) != 1
                or not re.fullmatch(r'[1-9][0-9]{0,11}', lengths[0])):
            self.reply(411, {'error': 'A fixed nonzero Content-Length is required.'})
            return
        size = int(lengths[0])
        if size > self.portal.max_mib * 1024**2:
            self.reply(413, {'error': 'ZIP exceeds the upload limit.'})
            return
        self.connection.settimeout(60)
        job = self.public_job(self.portal.upload(None, name, self.rfile, size, owner=owner, kind=kind[0]))
        if job['status'] == 'failed':
            self.reply(422, {'job': job, 'error': job['error']})
        else:
            self.reply(202, {'job': job})

    def do_GET(self):
        path = urlsplit(self.path).path
        match = re.fullmatch(r'/api/site/jobs/([a-f0-9]{32})(?:/(log|artifact))?', path)
        if not match and path != '/api/site/jobs':
            self.reply(404, {'error': 'Not found.'})
            return
        owner = self.identity()
        if owner is None:
            return
        if not match:
            jobs = self.portal.list_jobs(owner=owner)
            self.reply(200, {'jobs': [self.public_job(job) for job in jobs]})
            return
        job_id, action = match.groups()
        jobs = self.portal.list_jobs(job_id, owner=owner)
        if not jobs:
            self.reply(404, {'error': 'Job not found.'})
            return
        job = jobs[0]
        if action == 'log':
            self.reply(200, self.portal.read_log(job_id, False), 'text/plain; charset=utf-8')
        elif action == 'artifact':
            if job['status'] not in ('published', 'superseded'):
                self.reply(409, {'error': 'The build artifact is not available.'})
                return
            with self.portal.cv:
                claim = self.portal.db.execute('SELECT attempt FROM claims WHERE id=?', (job_id,)).fetchone()
            if not claim:
                self.reply(404, {'error': 'Build artifact not found.'})
                return
            artifact = self.portal.jobs_dir / job_id / f'attempt-{claim[0]}' / 'build.zip'
            try:
                source = artifact.open('rb')
            except FileNotFoundError:
                self.reply(404, {'error': 'Build artifact not found.'})
                return
            with source, suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
                self.connection.settimeout(60)
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                shutil.copyfileobj(source, self.wfile, 1024 * 1024)
        else:
            self.reply(200, {'job': self.public_job(job)})


class WorkerHandler(Handler):
    def _size(self, limit):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,12}', lengths[0]):
            self.reply(411, {'error': 'A fixed Content-Length is required.'})
            return None
        size = int(lengths[0])
        if size > limit:
            self.reply(413, {'error': 'Worker payload exceeds the size limit.'})
            return None
        return size

    def _dispatch(self):
        if not self.portal.worker_token or not secrets.compare_digest(
                self.headers.get('Authorization', '').encode('utf-8'), b'Bearer ' + self.portal.worker_token):
            self.reply(401, {'error': 'Worker authorization required.'}, WWW_Authenticate='Bearer')
            return
        self.connection.settimeout(60)
        route = urlsplit(self.path).path
        try:
            if self.command == 'POST' and route == '/api/worker/claim':
                job = self.portal.claim()
                self.reply(200, job) if job else self.reply(204, b'')
                return
            match = re.fullmatch(r'/api/worker/([a-f0-9]{32})/(source|heartbeat|complete|files/([a-z.]+))', route)
            if match:
                job_id, action, filename = match.groups()
                token = self.headers.get('X-Unity-Lease', '')
                if self.command == 'GET' and action == 'source':
                    with self.portal.source(job_id, token) as source:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/zip')
                        self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
                        self.send_header('Cache-Control', 'no-store')
                        self.end_headers()
                        shutil.copyfileobj(source, self.wfile, 1024 * 1024)
                    return
                if self.command == 'POST' and action == 'heartbeat':
                    self.portal.heartbeat(job_id, token)
                    self.reply(204, b'')
                    return
                if self.command == 'PUT' and filename in WORKER_FILES:
                    size = self._size(WORKER_FILES[filename])
                    if size is not None:
                        self.portal.store_result_file(job_id, token, filename, self.rfile, size)
                        self.reply(204, b'')
                    return
                if self.command == 'POST' and action == 'complete':
                    size = self._size(32 * 1024)
                    if size is not None:
                        report = json.loads(self.rfile.read(size))
                        if not isinstance(report, dict) or type(report.get('ok')) is not bool:
                            raise ValueError('Expected a result object with a boolean ok field.')
                        if not report['ok'] and (not isinstance(report.get('stage'), str) or
                                report['stage'] not in FAILURE_STAGES or not isinstance(report.get('error'), str) or
                                not 0 < len(report['error']) <= 4000):
                            raise ValueError('A valid failure stage and message are required.')
                        self.portal.complete(job_id, token, report)
                        self.reply(204, b'')
                    return
            self.reply(404, {'error': 'Not found.'})
        except LeaseExpired as error:
            self.reply(409, {'error': str(error)})
        except (ValueError, RecursionError) as error:
            self.reply(400, {'error': str(error)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except OSError:
            self.reply(500, {'error': 'Could not store or read job files.'})

    do_GET = do_POST = do_PUT = _dispatch


class GameHandler(Handler):
    def do_GET(self):
        path = urlsplit(self.path).path
        match = re.fullmatch(r'/play/([a-z0-9][a-z0-9-]{0,47})/?', path)
        if match:
            game = match[1]
            build = self.portal.active(game)
            if build:
                self.reply(302, b'', Location=f'/releases/{game}/{build}/')
                return
        match = re.fullmatch(r'/releases/([a-z0-9][a-z0-9-]{0,47})/([a-f0-9]{32})/(.*)', path)
        if match and self.portal.is_release(match[1], match[2]):
            send_asset(self, self.portal.releases / match[1] / match[2], match[3], 'public, max-age=31536000, immutable')
            return
        self.reply(404, {'error': 'No published Unity build.'})

    do_HEAD = do_GET


def main():
    parser = argparse.ArgumentParser(description='Unity Web build portal')
    parser.add_argument('--root', default=os.environ.get('UNITY_PORTAL_ROOT', '.portal'))
    parser.add_argument('--admin-port', type=int, default=8787)
    parser.add_argument('--game-port', type=int, default=8788)
    parser.add_argument('--worker-port', type=int, default=8789)
    parser.add_argument('--site-port', type=int, default=8790)
    args = parser.parse_args()
    token = os.environ.get('UNITY_ADMIN_TOKEN', '')
    if len(token) < 24 or not token.isascii():
        parser.error('Set UNITY_ADMIN_TOKEN to a random ASCII token of at least 24 characters.')
    worker_token = os.environ.get('UNITY_WORKER_TOKEN', '')
    if worker_token and (not re.fullmatch(r'[!-~]{24,256}', worker_token) or worker_token == token):
        parser.error('Set UNITY_WORKER_TOKEN to a separate random ASCII token of at least 24 characters.')
    try:
        site_tokens = json.loads(os.environ.get('UNITY_SITE_TOKENS', '{}'))
        if not isinstance(site_tokens, dict) or any(
            not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', key) or not isinstance(value, str)
            or not re.fullmatch(r'[!-~]{24,256}', value) or value in (token, worker_token)
            for key, value in site_tokens.items()
        ) or len(set(site_tokens.values())) != len(site_tokens):
            raise ValueError('Invalid site tokens.')
    except ValueError:
        parser.error('UNITY_SITE_TOKENS must be a JSON object mapping site IDs to distinct random tokens.')
    origin = os.environ.get('UNITY_GAME_ORIGIN', f'http://127.0.0.1:{args.game_port}')
    parsed = urlsplit(origin)
    if not parsed.hostname or parsed.netloc != parsed.netloc.lower() or parsed.username or parsed.path or parsed.query or parsed.fragment or not (
        parsed.scheme == 'https' or parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')
    ):
        parser.error('UNITY_GAME_ORIGIN must be an HTTPS origin (plain HTTP only for loopback).')
    with ThreadingHTTPServer(('127.0.0.1', args.admin_port), AdminHandler) as admin, \
            ThreadingHTTPServer(('127.0.0.1', args.game_port), GameHandler) as game, \
            ThreadingHTTPServer(('127.0.0.1', args.worker_port), WorkerHandler) as worker, \
            ThreadingHTTPServer(('127.0.0.1', args.site_port), SiteHandler) as site:
        portal = Portal(Path(args.root).resolve(), token, origin, int(os.environ.get('UNITY_MAX_UPLOAD_MIB', '2048')),
                        worker_token, site_tokens=site_tokens)
        AdminHandler.portal = GameHandler.portal = WorkerHandler.portal = SiteHandler.portal = portal
        listeners = (game, worker, site)
        threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in listeners]
        for thread in threads:
            thread.start()
        print(f'Admin: http://127.0.0.1:{admin.server_port}/admin | Games: {origin} | '
              f'Worker: http://127.0.0.1:{worker.server_port} | Site API: http://127.0.0.1:{site.server_port}', flush=True)
        try:
            admin.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            for server in listeners:
                server.shutdown()
            for thread in threads:
                thread.join()
            portal.close()


if __name__ == '__main__':
    main()
