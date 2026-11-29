import argparse
from collections import deque
import datetime as dt
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .archive import ArchiveError, inspect_project
from .build import BuildError, UnityWebBuilder, append_log, send_asset

SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,47}')
LOGS = ('platform.log', 'worker.log', 'guest.log', 'editor.log')


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Portal:
    def __init__(self, root, token, game_origin, max_mib, builder):
        self.token = token.encode('utf-8')
        self.game_origin = game_origin
        self.max_mib = max_mib
        self.builder = builder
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
            UPDATE jobs SET status='failed', error='Service stopped while this job was in progress.'
                WHERE status IN ('running', 'uploading');
        ''')
        self.queue = deque(row[0] for row in self.db.execute(
            "SELECT id FROM jobs WHERE status='queued' ORDER BY createdAt"))
        self.stopping = False
        self.worker = threading.Thread(target=self._work, name='unity-builder')
        self.worker.start()

    def close(self):
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        self.worker.join()
        self.db.close()

    def list_jobs(self, job_id=None):
        with self.cv:
            query = 'SELECT jobs.*, active.id AS activeBuildId FROM jobs LEFT JOIN active USING(game)'
            args = (job_id,) if job_id else ()
            if job_id:
                query += ' WHERE jobs.id=?'
            else:
                query += " WHERE jobs.status!='uploading' ORDER BY createdAt DESC LIMIT 250"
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

    def upload(self, game, filename, stream, remaining):
        job_id = uuid.uuid4().hex
        directory = self.jobs_dir / job_id
        directory.mkdir()
        with self.cv, self.db:
            self.db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)',
                            (job_id, game, filename, None, 'uploading', 'archive', None, now()))
        source = directory / 'source.zip'
        try:
            with (directory / 'upload.tmp').open('xb') as output:
                while remaining > 0:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ArchiveError('archive', 'Upload ended before all ZIP bytes arrived.')
                    output.write(chunk)
                    remaining -= len(chunk)
            (directory / 'upload.tmp').rename(source)
            info = inspect_project(source)
            append_log(directory, f'ZIP accepted. Unity {info.version}.')
        except (ArchiveError, OSError) as error:
            stage = getattr(error, 'stage', 'archive')
            (directory / 'upload.tmp').unlink(missing_ok=True)
            append_log(directory, str(error))
            self._set(job_id, 'failed', stage, str(error)[:4000])
            return self.list_jobs(job_id)[0]
        with self.cv:
            self._set(job_id, 'queued', 'queued', version=info.version)
            queued = self.list_jobs(job_id)[0]
            self.queue.append(job_id)
            self.cv.notify()
            return queued

    def _advance(self, job_id, stage):
        self._set(job_id, 'running', stage)
        append_log(self.jobs_dir / job_id, f'[{now()}] phase={stage}')

    def _work(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.stopping or self.queue)
                if self.stopping:
                    return
                job_id = self.queue.popleft()
            job = self.list_jobs(job_id)[0]
            directory = self.jobs_dir / job_id
            stage = 'worker'
            try:
                web, entry, mode = self.builder.build(directory, job['version'],
                                                      lambda phase: self._advance(job_id, phase))
                stage = 'publish'
                if entry != 'index.html' or mode != 'web':
                    raise BuildError('publish', 'Unexpected Unity artifact entry point or runtime.')
                self._advance(job_id, stage)
                self._publish(job, web)
            except Exception as error:
                stage = getattr(error, 'stage', stage)
                self._set(job_id, 'failed', stage, str(error)[:4000])
                append_log(directory, f'Failed [{stage}]: {error}')
            finally:
                (directory / 'build.zip').unlink(missing_ok=True)
                shutil.rmtree(directory / 'web', ignore_errors=True)

    def _publish(self, job, web):
        game, job_id = job['game'], job['id']
        target = self.releases / game / job_id
        target.parent.mkdir(parents=True, exist_ok=True)
        web.rename(target)
        with self.cv, self.db:
            self.db.execute("UPDATE jobs SET status='superseded' WHERE id=(SELECT id FROM active WHERE game=?)", (game,))
            self.db.execute('INSERT INTO active VALUES (?,?) ON CONFLICT(game) DO UPDATE SET id=excluded.id', (game, job_id))
            self.db.execute("UPDATE jobs SET status='published',stage='published' WHERE id=?", (job_id,))

    def read_log(self, job_id, download):
        limit = 16 * 1024**2 if download else 64 * 1024
        sections = []
        for name in LOGS:
            path = self.jobs_dir / job_id / name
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
    args = parser.parse_args()
    token = os.environ.get('UNITY_ADMIN_TOKEN', '')
    if len(token) < 24 or not token.isascii():
        parser.error('Set UNITY_ADMIN_TOKEN to a random ASCII token of at least 24 characters.')
    origin = os.environ.get('UNITY_GAME_ORIGIN', f'http://127.0.0.1:{args.game_port}')
    parsed = urlsplit(origin)
    if not parsed.hostname or parsed.netloc != parsed.netloc.lower() or parsed.username or parsed.path or parsed.query or parsed.fragment or not (
        parsed.scheme == 'https' or parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')
    ):
        parser.error('UNITY_GAME_ORIGIN must be an HTTPS origin (plain HTTP only for loopback).')
    with ThreadingHTTPServer(('127.0.0.1', args.admin_port), AdminHandler) as admin, \
            ThreadingHTTPServer(('127.0.0.1', args.game_port), GameHandler) as game:
        portal = Portal(Path(args.root).resolve(), token, origin, int(os.environ.get('UNITY_MAX_UPLOAD_MIB', '2048')),
                        UnityWebBuilder(int(os.environ.get('UNITY_BUILD_TIMEOUT_SECONDS', '3600'))))
        AdminHandler.portal = GameHandler.portal = portal
        thread = threading.Thread(target=game.serve_forever, daemon=True)
        thread.start()
        print(f'Admin: http://127.0.0.1:{admin.server_port}/admin | Games: {origin}', flush=True)
        try:
            admin.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            game.shutdown()
            thread.join()
            portal.close()


if __name__ == '__main__':
    main()
