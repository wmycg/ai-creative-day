import functools
import mimetypes
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .archive import ArchiveError, safe_parts
from .sdk import BuildError, build_artifact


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


def smoke_test(directory, *, unity_export=False):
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
                    def route_asset(route):
                        if not route.request.url.startswith(origin + '/'):
                            route.abort()
                        elif unity_export and urlsplit(route.request.url).path.endswith('.loader.js'):
                            response = route.fetch(max_redirects=0)
                            headers = {key: value for key, value in response.headers.items()
                                       if key not in ('content-encoding', 'content-length')}
                            monitor = b'''\n; if (typeof createUnityInstance === 'function') {
                              const startUnity = createUnityInstance;
                              createUnityInstance = function (...args) {
                                return startUnity.apply(this, args).then(instance => {
                                  requestAnimationFrame(() => requestAnimationFrame(() => {
                                    window.__portalUnityCanvas = args[0];
                                  }));
                                  return instance;
                                });
                              };
                            }\n'''
                            route.fulfill(response=response, headers=headers, body=response.body() + monitor)
                        else:
                            route.continue_()
                    context.route('**/*', route_asset)
                    page = context.new_page()
                    page.on('pageerror', lambda error: issues.append(str(error)))
                    page.on('dialog', lambda dialog: (issues.append(dialog.message), dialog.dismiss()))
                    page.on('response', lambda response: issues.append(f'HTTP {response.status}: {response.url}')
                            if response.status >= 400 and response.request.resource_type != 'image' else None)
                    page.goto(origin + '/', wait_until='domcontentloaded', timeout=30_000)
                    if unity_export:
                        start = page.locator('#start-game')
                        if start.is_visible():
                            start.click(timeout=10_000)
                        page.wait_for_function('''() => {
                            const canvas = window.__portalUnityCanvas;
                            return canvas?.isConnected && canvas.getClientRects().length > 0 &&
                                   canvas.getBoundingClientRect().width > 0 && canvas.getBoundingClientRect().height > 0;
                        }''', timeout=120_000)
                    else:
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
        directory = build_artifact(project_dir, engine_version, self.timeout, advance)
        advance('startup')
        smoke_test(directory)
        return directory, 'index.html', 'web'
