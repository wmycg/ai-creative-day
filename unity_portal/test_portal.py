import gzip
import http.client
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .archive import ArchiveError, extract_project, inspect_project
from .build import BuildError, asset_headers, smoke_test
from .server import AdminHandler, GameHandler, Portal
from .sdk import build_unity_web


def project(version='6000.3.2f1', root='Game/', manifest='{"dependencies":{}}', extra=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(root + 'ProjectSettings/ProjectVersion.txt', f'm_EditorVersion: {version}\r\n')
        archive.writestr(root + 'Packages/manifest.json', manifest)
        archive.writestr(root + 'Assets/Start.unity', 'test')
        for name, value in (extra or {}).items():
            archive.writestr(name, value)
    return data.getvalue()


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'project.zip'

    def test_nested_project_and_cache(self):
        self.path.write_bytes(project(extra={'Game/Library/cache': 'skip', 'README.txt': 'skip'}))
        target = self.path.parent / 'work'
        self.assertEqual(inspect_project(self.path).version, '6000.3.2f1')
        extract_project(self.path, target)
        self.assertTrue((target / 'Assets/Start.unity').is_file())
        self.assertFalse((target / 'Library').exists())
        self.assertFalse((target / 'README.txt').exists())

    def test_rejections_report_phase(self):
        for label, data in (
            ('version', project(version='6000.2.1f1')),
            ('packages', project(manifest='{"dependencies":{"com.example":"file:../missing"}}')),
            ('archive', project(extra={'Game/Assets/start.unity': 'duplicate'})),
            ('archive', b'not a ZIP'),
        ):
            with self.subTest(label=label):
                self.path.write_bytes(data)
                with self.assertRaises(ArchiveError) as failure:
                    inspect_project(self.path)
                self.assertEqual(failure.exception.stage, label)


class SDKTests(unittest.TestCase):
    def test_build_result_and_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'original.zip'
            source.write_bytes(project())
            output = root / 'result'

            def execute(command, **_kwargs):
                self.assertEqual(command[command.index('-Version') + 1], '6000.3.2f1')
                self.assertEqual((output / 'source.zip').read_bytes(), source.read_bytes())
                (output / 'result.json').write_text('{"ok":true}', encoding='utf-8')
                (output / 'editor.log').write_text('Fixture build.', encoding='utf-8')
                with zipfile.ZipFile(output / 'build.zip', 'w') as bundle:
                    bundle.writestr('index.html', '<canvas></canvas>')
                return SimpleNamespace(returncode=0)

            settings = dict.fromkeys(('UNITY_VM_NAME', 'UNITY_VM_CHECKPOINT', 'UNITY_VM_CREDENTIAL'), 'fixture')
            with patch.dict(os.environ, settings), patch('unity_portal.sdk.os.name', 'nt'), \
                    patch('unity_portal.sdk.subprocess.run', side_effect=execute):
                result = build_unity_web(source, output)
            self.assertEqual((result.engine_version, result.entry_point, result.runtime),
                             ('6000.3.2f1', 'index.html', 'web'))
            self.assertTrue((result.artifact_dir / result.entry_point).is_file())
            self.assertEqual([path.name for path in result.logs], ['worker.log', 'editor.log'])
            self.assertFalse((output / 'source.zip').exists())
            self.assertFalse((output / 'build.zip').exists())

    def test_version_mismatch_does_not_create_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'original.zip'
            source.write_bytes(project())
            with self.assertRaises(BuildError) as failure:
                build_unity_web(source, root / 'result', engine_version='6000.3.3f1')
            self.assertEqual(failure.exception.stage, 'version')
            self.assertFalse((root / 'result').exists())


class FixtureBuilder:
    def build(self, directory, version, advance):
        advance('worker')
        if version == '6000.3.3f1':
            (directory / 'editor.log').write_text('Package failed to resolve.', encoding='utf-8')
            raise BuildError('packages', 'Missing package')
        output = directory / 'web'
        output.mkdir()
        (output / 'index.html').write_text('<canvas></canvas>', encoding='ascii')
        (output / 'game.wasm.gz').write_bytes(gzip.compress(b'\x00asm\x01\x00\x00\x00'))
        advance('startup')
        if version == '6000.3.4f1':
            raise BuildError('startup', 'Unity runtime did not start.')
        return output, 'index.html', 'web'


class PortalTests(unittest.TestCase):
    token = 'a-test-token-with-enough-bytes'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.game = self.start(GameHandler)
        self.admin = self.start(AdminHandler)
        self.portal = Portal(Path(self.temp.name), self.token, f'http://127.0.0.1:{self.game}', 1, FixtureBuilder())
        self.addCleanup(self.portal.close)
        GameHandler.portal = AdminHandler.portal = self.portal

    def start(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def call(self, port, path, method='GET', data=None, admin=False):
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            headers = {'Authorization': 'Bearer ' + self.token} if admin else {}
            client.request(method, path, data, headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            client.close()

    def upload(self, data):
        status, _, result = self.call(self.admin, '/api/jobs?game=demo&name=Demo.zip', 'POST', data, admin=True)
        return status, json.loads(result)['job']

    def terminal(self, job_id):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            current = self.portal.list_jobs(job_id)[0]
            if current['status'] in ('published', 'failed'):
                return current
            time.sleep(0.02)
        self.fail(f'Job not completed: {job_id}')

    def test_authentication_and_invalid_zip(self):
        self.assertEqual(self.call(self.admin, '/api/jobs')[0], 401)
        self.assertEqual(self.call(self.game, '/api/jobs', admin=True)[0], 404)
        status, job = self.upload(b'not a zip')
        self.assertEqual((status, job['status'], job['stage']), (422, 'failed', 'archive'))
        self.assertEqual(self.call(self.admin, f'/api/jobs/{job["id"]}/log')[0], 401)

    def test_release_switch_and_failed_build_preserve_play(self):
        self.assertEqual(self.call(self.game, '/play/demo')[0], 404)
        code, first = self.upload(project())
        self.assertEqual(code, 202)
        self.assertEqual(self.terminal(first['id'])['status'], 'published')
        _, headers, _ = self.call(self.game, '/play/demo')
        previous = headers['Location']
        self.assertEqual(self.call(self.game, previous)[0], 200)
        _, headers, _ = self.call(self.game, previous + 'game.wasm.gz', 'HEAD')
        self.assertEqual(headers['Content-Type'], 'application/wasm')
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        for version, stage in (('6000.3.3f1', 'packages'), ('6000.3.4f1', 'startup')):
            _, bad = self.upload(project(version))
            self.assertEqual(self.terminal(bad['id'])['stage'], stage)
            self.assertEqual(self.call(self.game, '/play/demo')[1]['Location'], previous)
        logs = self.call(self.admin, f'/api/jobs/{bad["id"]}/log', admin=True)[2]
        self.assertIn(b'Failed [startup]', logs)
        _, latest = self.upload(project('6000.3.5f1'))
        self.assertEqual(self.terminal(latest['id'])['status'], 'published')
        self.assertEqual(self.portal.list_jobs(first['id'])[0]['status'], 'superseded')
        self.assertNotEqual(self.call(self.game, '/play/demo')[1]['Location'], previous)
        self.assertEqual(self.call(self.game, previous)[0], 200)

    def test_mime_variants(self):
        self.assertEqual(asset_headers(Path('game.framework.js.br')), ('application/javascript', 'br'))
        self.assertEqual(asset_headers(Path('game.wasm.unityweb')), ('application/octet-stream', None))


@unittest.skipUnless(os.environ.get('UNITY_TEST_BROWSER'), 'Set UNITY_TEST_BROWSER=1 for browser startup tests')
class BrowserTests(unittest.TestCase):
    def test_startup_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            page = directory / 'index.html'
            html = '''<!doctype html><body data-unity-status="idle"><button id="start-game">Start</button>
                <div id="unity-status">Startup error fixture</div><canvas id="unity-canvas"></canvas>
                <script>document.querySelector('button').onclick=()=>document.body.dataset.unityStatus='STATE';</script>'''
            page.write_text(html.replace('STATE', 'ready'), encoding='utf-8')
            smoke_test(directory)
            page.write_text(html.replace('STATE', 'error'), encoding='utf-8')
            with self.assertRaisesRegex(BuildError, 'Startup error fixture'):
                smoke_test(directory)


if __name__ == '__main__':
    unittest.main()
