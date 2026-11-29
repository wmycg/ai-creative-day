import hashlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from urllib.parse import quote
from zipfile import ZipFile

from aiohttp.test_utils import TestClient, TestServer

from ue_platform.server import create_app
from ue_platform.state import State

ADMIN = {'Authorization': 'Bearer admin-test'}
GPU = {'Authorization': 'Bearer gpu-test'}
ENTRY = 'Windows/Game.exe'


def package(entry=ENTRY, *, binary=None, extra=None):
    if binary is None:
        pe = bytearray(512)
        pe[:2] = b'MZ'
        struct.pack_into('<I', pe, 60, 64)
        struct.pack_into('<4sHHIIIHHH', pe, 64, b'PE\0\0', 0x8664, 1, 0, 0, 0, 240, 2, 0x20B)
        binary = pe
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w') as archive:
        archive.writestr(entry, binary)
        if extra:
            archive.writestr(extra, b'content')
    return buffer.getvalue()


class PrebuiltTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.client = TestClient(TestServer(create_app(self.root, 'admin-test', {
            'gpu': {'role': 'gpu', 'token': 'gpu-test'},
        })))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def upload(self, data, entry=ENTRY, auth=ADMIN):
        headers = dict(auth)
        if entry is not None:
            headers['X-UE-Entry'] = quote(entry, safe='/')
        return await self.client.post('/api/admin/builds', headers=headers, data=data)

    async def parse(self, response, status):
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def test_candidate_and_gpu_download(self):
        entry = 'Windows/游戏.exe'
        data = package(entry)
        bid = (await self.parse(await self.upload(data, entry), 202))['id']
        self.assertEqual((await self.client.post('/api/play')).status, 409)
        self.assertEqual((await self.client.post(f'/api/play?build={bid}')).status, 409)
        self.assertEqual((await self.client.get(f'/api/admin/builds/{bid}')).status, 401)
        status = await self.parse(await self.client.get(f'/api/admin/builds/{bid}', headers=ADMIN), 200)
        self.assertEqual(status, {'id': bid, 'status': 'candidate', 'phase': 'imported'})
        builds = await self.parse(await self.client.get('/api/admin/builds', headers=ADMIN), 200)
        self.assertEqual(builds['builds'][0]['status'], 'candidate')
        log = await self.client.get(f'/api/admin/builds/{bid}/log', headers=ADMIN)
        self.assertIn('SHA-256', await log.text())
        session = await self.parse(await self.client.post(f'/api/admin/builds/{bid}/smoke', headers=ADMIN), 202)
        job = (await self.parse(await self.client.post('/node/gpu/claim', headers=GPU), 200))['job']
        self.assertEqual(job['id'], session['id'])
        self.assertEqual(job['entry'], entry)
        self.assertEqual(job['sha256'], hashlib.sha256(data).hexdigest())
        response = await self.client.get(f"/node/gpu/{job['id']}/artifact", headers=GPU, params={'lease': job['lease']})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), data)
        self.assertEqual((await self.client.post('/node/build/claim', headers=GPU)).status, 404)

    async def test_rejections_leave_no_packages(self):
        self.assertEqual((await self.upload(package(), auth={})).status, 401)
        data = package()
        corrupt = data.replace(b'MZ', b'NZ', 1)
        for body, entry in [(data, None), (data, 'missing.exe'), (b'not zip', ENTRY),
                            (corrupt, ENTRY), (package(binary=b'not PE'), ENTRY),
                            (package(extra='../escape'), ENTRY), (package(extra='windows/game.EXE'), ENTRY)]:
            with self.subTest(entry=entry, length=len(body)):
                response = await self.upload(body, entry)
                self.assertEqual(response.status, 400, await response.text())
        self.assertFalse(any(path.is_dir() for path in self.root.iterdir()))

    async def test_stable_version_and_existing_binding(self):
        data = package()
        old = (await self.parse(await self.upload(data), 202))['id']
        state = State(self.root / 'state.sqlite3')
        self.addCleanup(state._db.close)
        smoke = state.enqueue(old)
        gpu = state.claim_gpu('gpu')
        state.gpu_ready('gpu', gpu['id'], gpu['lease'])
        state.confirm(smoke['id'])  # Database transition only; this does not attest to real streaming.
        state.gpu_clean('gpu', gpu['id'], gpu['lease'], True)
        bound = state.enqueue()
        state.end(bound['id'])
        self.assertEqual((await self.upload(b'broken')).status, 400)
        new = (await self.parse(await self.upload(data), 202))['id']
        self.assertEqual(state.active()['id'], old)
        smoke = state.enqueue(new)
        gpu = state.claim_gpu('gpu')
        state.gpu_ready('gpu', gpu['id'], gpu['lease'])
        self.assertEqual((await self.client.post(f"/api/admin/smoke/{smoke['id']}/confirm", headers=ADMIN,
                                                 json={'token': 'bogus', 'frames': 20})).status, 401)
        self.assertEqual(state.active()['id'], old)
        state.confirm(smoke['id'])
        self.assertEqual(state.enqueue()['build_id'], new)
        self.assertEqual(state.session(bound['id'])['build_id'], old)
        pinned = await self.parse(await self.client.post(f'/api/play?build={old}'), 202)
        self.assertEqual(state.session(pinned['id'])['build_id'], old)
