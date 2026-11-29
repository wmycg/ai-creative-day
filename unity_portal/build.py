import functools
import json
import mimetypes
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .archive import ArchiveError, extract_web, safe_parts


class BuildError(RuntimeError):
    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


def asset_headers(path):
    name = path.name.lower()
    encoding = {'gz': 'gzip', 'br': 'br'}.get(name.rsplit('.', 1)[-1])
    if encoding:
        name = name.rsplit('.', 1)[0]
    suffix = Path(name).suffix
    if suffix == '.unityweb':
        return 'application/octet-stream', None
    types = {'.wasm': 'application/wasm', '.js': 'application/javascript',
             '.data': 'application/octet-stream', '.html': 'text/html; charset=utf-8'}
    return types.get(suffix) or mimetypes.types_map.get(suffix, 'application/octet-stream'), encoding


def send_asset(handler, base, relative, cache='no-store'):
    try:
        relative = unquote(relative, errors='strict')
        parts = safe_parts(relative) if relative else ('index.html',)
        path = base.joinpath(*parts)
        file = path.open('rb')
    except (ArchiveError, OSError, UnicodeError):
        handler.send_error(404)
        return
    with file:
        content_type, encoding = asset_headers(path)
        handler.send_response(200)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(os.fstat(file.fileno()).st_size))
        handler.send_header('Cache-Control', cache)
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        handler.send_header('Cross-Origin-Embedder-Policy', 'require-corp')
        handler.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        if encoding:
            handler.send_header('Content-Encoding', encoding)
        handler.end_headers()
        if handler.command == 'GET':
            try:
                shutil.copyfileobj(file, handler.wfile, 1024 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass


class SmokeHandler(BaseHTTPRequestHandler):
    def __init__(self, directory, *args):
        self.directory = directory
        super().__init__(*args)

    def do_GET(self):
        send_asset(self, self.directory, urlsplit(self.path).path.lstrip('/'))

    do_HEAD = do_GET

    def log_message(self, *_args):
        pass


def smoke_test(directory):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise BuildError('startup', 'Install Playwright: python -m pip install playwright') from error

    with ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(SmokeHandler, directory)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f'http://127.0.0.1:{server.server_port}'
        issues = []
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    channel=os.environ.get('UNITY_BROWSER_CHANNEL', 'msedge'),
                    chromium_sandbox=True, args=['--enable-unsafe-swiftshader'])
                try:
                    context = browser.new_context(service_workers='block', accept_downloads=False)
                    context.route('**/*', lambda route: route.continue_() if
                                  route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.on('pageerror', lambda error: issues.append(str(error)))
                    page.on('dialog', lambda dialog: (issues.append(dialog.message), dialog.dismiss()))
                    page.on('response', lambda response: issues.append(f'HTTP {response.status}: {response.url}')
                            if response.status >= 400 and response.request.resource_type != 'image' else None)
                    page.goto(origin + '/', wait_until='domcontentloaded', timeout=30_000)
                    page.locator('#start-game').click(timeout=10_000)
                    page.wait_for_function("['ready', 'error'].includes(document.body.dataset.unityStatus)",
                                           timeout=120_000)
                    if page.locator('body').get_attribute('data-unity-status') != 'ready':
                        issues.append(page.locator('#unity-status').inner_text(timeout=2000))
                    if not page.locator('#unity-canvas').is_visible():
                        issues.append('Unity canvas is not visible.')
                    if issues:
                        raise BuildError('startup', '\n'.join(issues[:8]))
                finally:
                    browser.close()
        except BuildError:
            raise
        except Exception as error:
            details = '\n'.join(issues[:8])
            raise BuildError('startup', f'Browser startup check failed: {error}\n{details}') from error
        finally:
            server.shutdown()
            thread.join()


def append_log(directory, text):
    with (directory / 'platform.log').open('a', encoding='utf-8') as log:
        log.write(text.rstrip() + '\n')


class UnityWebBuilder:
    def __init__(self, timeout):
        self.timeout = timeout

    def build(self, project_dir, engine_version, advance):
        # project_dir is the private job directory; only the VM expands and opens source.zip.
        advance('worker')
        missing = [key for key in ('UNITY_VM_NAME', 'UNITY_VM_CHECKPOINT', 'UNITY_VM_CREDENTIAL')
                   if not os.environ.get(key)]
        if missing or os.name != 'nt':
            raise BuildError('worker', 'Windows Hyper-V worker is not configured. Required: ' + ', '.join(missing))
        script = Path(__file__).with_name('hyperv.ps1')
        try:
            with (project_dir / 'worker.log').open('wb') as log:
                result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-File', str(script),
                                         '-JobDir', str(project_dir), '-Version', engine_version,
                                         '-TimeoutSeconds', str(self.timeout)], stdout=log, stderr=subprocess.STDOUT,
                                        timeout=self.timeout + 900, check=False)
        except (subprocess.TimeoutExpired, OSError) as error:
            raise BuildError('worker', f'Hyper-V worker could not finish: {error}') from error
        if result.returncode:
            raise BuildError('worker', 'Hyper-V worker failed; see worker.log for details.')
        try:
            report = json.loads((project_dir / 'result.json').read_text(encoding='utf-8-sig'))
            if not isinstance(report, dict) or type(report.get('ok')) is not bool:
                raise ValueError('Invalid result schema.')
        except (ValueError, OSError) as error:
            raise BuildError('worker', f'Missing or invalid worker result: {error}') from error
        if not report['ok']:
            stage = report.get('stage')
            if stage not in ('archive', 'version', 'worker', 'license', 'packages', 'import', 'scenes', 'build', 'artifact'):
                stage = 'build'
            raise BuildError(stage, str(report.get('error') or 'Unity build failed. See editor.log.')[:4000])
        advance('artifact')
        directory = project_dir / 'web'
        extract_web(project_dir / 'build.zip', directory)
        advance('startup')
        smoke_test(directory)
        return directory, 'index.html', 'web'
