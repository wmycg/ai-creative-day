"""Run the Windows Unity build worker independently of the portal."""

import http.client
import ipaddress
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .archive import UNITY_VERSION
from .build import BuildError

CHUNK_SIZE = 1024**2
FILES = {'worker.log': 256 * CHUNK_SIZE, 'guest.log': 256 * CHUNK_SIZE,
         'editor.log': 256 * CHUNK_SIZE, 'build.zip': 25 * 1024**3}
FAILURE_STAGES = {'archive', 'version', 'worker', 'license', 'packages', 'import', 'scenes', 'build', 'artifact'}
VM_SETTINGS = ('UNITY_VM_NAME', 'UNITY_VM_CHECKPOINT', 'UNITY_VM_CREDENTIAL')


class WorkerError(RuntimeError):
    pass


class TemporaryFailure(WorkerError):
    pass


class LeaseExpired(WorkerError):
    pass


def _origin(value):
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise WorkerError('Invalid UNITY_PORTAL_URL.') from None
    if (not host or parsed.scheme not in ('http', 'https') or parsed.username is not None
            or parsed.path not in ('', '/') or '?' in value or '#' in value
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise WorkerError('UNITY_PORTAL_URL must be an HTTP(S) origin.')
    if parsed.scheme == 'http':
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == 'localhost'
        if not loopback:
            raise WorkerError('UNITY_PORTAL_URL requires HTTPS outside loopback.')
        if host == 'localhost':
            host = '127.0.0.1'
    return parsed.scheme, host, port


def _valid_token(token):
    return isinstance(token, str) and bool(re.fullmatch(r'[!-~]+', token))


def _failure(stage, error):
    return {'ok': False, 'stage': stage, 'error': error[:4000]}


def _result(report):
    if not isinstance(report, dict) or type(report.get('ok')) is not bool:
        return _failure('worker', 'Missing or invalid worker result.')
    stage = report.get('stage')
    if report['ok']:
        return {'ok': True, 'stage': stage if isinstance(stage, str) and stage else 'complete', 'error': None}
    if not isinstance(stage, str) or stage not in FAILURE_STAGES:
        stage = 'build'
    return _failure(stage, str(report.get('error') or 'Unity build failed. See editor.log.'))


class Worker:
    def __init__(self, origin, token, executor, *, timeout=30, max_source_bytes=2048 * CHUNK_SIZE):
        self.scheme, self.host, self.port = _origin(origin)
        if not _valid_token(token):
            raise WorkerError('Invalid or missing UNITY_WORKER_TOKEN.')
        self.token = token
        self.executor = executor
        self.timeout = timeout
        self.max_source_bytes = max_source_bytes
        self.tls = ssl.create_default_context() if self.scheme == 'https' else None

    @contextmanager
    def _request(self, method, path, expected, *, lease=None, body=None, size=0, content_type=None):
        headers = {'Authorization': f'Bearer {self.token}'}
        if lease is not None:
            headers['X-Unity-Lease'] = lease
        if method != 'GET':
            headers['Content-Length'] = str(size)
        if content_type:
            headers['Content-Type'] = content_type
        try:
            connection = (http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self.tls)
                          if self.tls else http.client.HTTPConnection(self.host, self.port, timeout=self.timeout))
            with closing(connection):
                connection.request(method, path, body=body, headers=headers)
                with connection.getresponse() as response:
                    if response.status == 409 and lease is not None:
                        raise LeaseExpired('The job lease expired.')
                    if response.status not in expected:
                        message = f'Portal returned HTTP {response.status} for {method}.'
                        if response.status in (408, 425, 429) or 500 <= response.status < 600:
                            raise TemporaryFailure(message)
                        raise WorkerError(message)
                    yield response
        except ssl.SSLCertVerificationError:
            raise WorkerError('Could not verify the portal TLS certificate.') from None
        except (OSError, http.client.HTTPException):
            raise TemporaryFailure('The portal HTTP connection failed.') from None

    def _claim(self):
        with self._request('POST', '/api/worker/claim', (200, 204)) as response:
            if response.status == 204:
                return None
            data = response.read(16 * 1024 + 1)
        try:
            if len(data) > 16 * 1024:
                raise ValueError
            claim = json.loads(data)
            job_id, version = claim['id'], claim['version']
            lease, interval = claim['leaseToken'], claim['heartbeatSeconds']
            if (not isinstance(job_id, str) or not re.fullmatch(r'[\w-]+', job_id, re.ASCII)
                    or not isinstance(version, str) or not version or not _valid_token(lease)
                    or type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            raise WorkerError('Portal returned an invalid job claim.') from None
        return f'/api/worker/{job_id}', version, lease, interval

    def _heartbeat(self, job, lease, interval, stop, lost):
        delay = interval
        while not stop.wait(delay):
            try:
                with self._request('POST', job + '/heartbeat', (204,), lease=lease):
                    pass
                delay = interval
            except TemporaryFailure:
                delay = min(interval, 2)
            except WorkerError:
                lost.set()
                return

    def _retry(self, operation, lost):
        delay = 1
        while not lost.is_set():
            try:
                return operation()
            except TemporaryFailure:
                lost.wait(delay)
                delay = min(delay * 2, 10)
        raise LeaseExpired('The job lease is no longer valid.')

    def _download(self, job, lease, target, lost):
        with self._request('GET', job + '/source', (200,), lease=lease) as response:
            length = response.length
            if length is not None and length > self.max_source_bytes:
                raise BuildError('archive', 'Source ZIP exceeds the worker size limit.')
            received = 0
            try:
                output = target.open('wb')
            except OSError:
                raise BuildError('worker', 'Could not open the local source ZIP.') from None
            with output:
                while not lost.is_set():
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > self.max_source_bytes:
                        raise BuildError('archive', 'Source ZIP exceeds the worker size limit.')
                    try:
                        output.write(chunk)
                    except OSError:
                        raise BuildError('worker', 'Could not write the local source ZIP.') from None
            if lost.is_set():
                raise LeaseExpired('The job lease is no longer valid.')
            if length is not None and received != length:
                raise TemporaryFailure('The source ZIP transfer ended early.')
            if not received:
                raise BuildError('archive', 'The source ZIP is empty.')

    def _upload(self, job, lease, file, lost):
        with file.open('rb') as stream:
            size = os.fstat(stream.fileno()).st_size

            def chunks():
                remaining = size
                while remaining:
                    if lost.is_set():
                        raise LeaseExpired('The job lease is no longer valid.')
                    try:
                        chunk = stream.read(min(CHUNK_SIZE, remaining))
                    except OSError:
                        raise BuildError('worker', f'Could not read {file.name}.') from None
                    if not chunk:
                        raise BuildError('worker', f'{file.name} changed during upload.')
                    remaining -= len(chunk)
                    yield chunk

            with self._request('PUT', f'{job}/files/{file.name}', (204,), lease=lease,
                               body=chunks(), size=size, content_type='application/octet-stream'):
                pass

    def _run_job(self, job, version, lease, directory, lost):
        try:
            self._retry(lambda: self._download(job, lease, directory / 'source.zip', lost), lost)
            if lost.is_set():
                return
            try:
                report = _result(self.executor(directory, version))
            except BuildError:
                raise
            except Exception:
                report = _failure('worker', 'The build executor failed.')
        except BuildError as error:
            report = _failure(error.stage, str(error))

        if report['ok'] and not (directory / 'build.zip').is_file():
            report = _failure('artifact', 'The build executor did not produce build.zip.')
        for name, limit in FILES.items():
            file = directory / name
            if not file.is_file() or (name == 'build.zip' and not report['ok']):
                continue
            try:
                if file.stat().st_size > limit:
                    raise BuildError('artifact' if name == 'build.zip' else 'worker', f'{name} exceeds its size limit.')
                self._retry(lambda: self._upload(job, lease, file, lost), lost)
            except BuildError as error:
                if report['ok']:
                    report = _failure(error.stage, str(error))
            except OSError:
                if report['ok']:
                    report = _failure('worker', f'Could not open {name}.')

        body = json.dumps(report).encode('utf-8')
        completion_uncertain = False

        def complete():
            nonlocal completion_uncertain
            try:
                with self._request('POST', job + '/complete', (204,), lease=lease,
                                   body=body, size=len(body), content_type='application/json'):
                    pass
            except TemporaryFailure:
                completion_uncertain = True
                raise
            except LeaseExpired:
                completion_uncertain = False
                raise

        try:
            self._retry(complete, lost)
        except LeaseExpired:
            if completion_uncertain:
                # Completion may have succeeded even though its response was lost and the heartbeat got a 409.
                complete()
            else:
                raise

    def run_once(self):
        """Return whether a job was claimed and handled on this polling pass."""
        claim = self._claim()
        if claim is None:
            return False
        job, version, lease, interval = claim
        stop = threading.Event()
        lost = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(job, lease, interval, stop, lost), daemon=True)
        heartbeat.start()
        try:
            with tempfile.TemporaryDirectory(prefix='unity-worker-') as temporary:
                self._run_job(job, version, lease, Path(temporary), lost)
        except LeaseExpired:
            pass
        finally:
            stop.set()
            heartbeat.join()
        return True


class HyperVExecutor:
    def __init__(self, timeout):
        if os.name != 'nt':
            raise WorkerError('The Hyper-V worker requires Windows.')
        missing = [key for key in VM_SETTINGS if not os.environ.get(key, '').strip()]
        if missing:
            raise WorkerError('Missing Hyper-V configuration: ' + ', '.join(missing))
        if not 1 <= timeout <= 86400:
            raise WorkerError('UNITY_BUILD_TIMEOUT_SECONDS must be between 1 and 86400.')
        self.timeout = timeout
        self.env = {key: value for key, value in os.environ.items()
                    if key.upper() not in ('UNITY_WORKER_TOKEN', 'UNITY_PORTAL_URL')}
        powershell = shutil.which('powershell.exe')
        script = Path(__file__).resolve().with_name('hyperv.ps1')
        if not powershell or not script.is_file():
            raise WorkerError('Windows PowerShell or the Hyper-V build script is unavailable.')
        self.command = [powershell, '-NoProfile', '-NonInteractive']
        self.script = script
        preflight = """
$ErrorActionPreference = 'Stop'
$credential = Import-Clixml -LiteralPath $env:UNITY_VM_CREDENTIAL
if ($credential -isnot [System.Management.Automation.PSCredential]) { exit 1 }
$vm = @(Get-VM -Name $env:UNITY_VM_NAME)
if ($vm.Count -ne 1 -or $vm[0].Name -ne $env:UNITY_VM_NAME -or $vm[0].State -ne 'Off') { exit 1 }
$checkpoint = @(Get-VMSnapshot -VM $vm[0] -Name $env:UNITY_VM_CHECKPOINT)
if ($checkpoint.Count -ne 1 -or $checkpoint[0].Name -ne $env:UNITY_VM_CHECKPOINT) { exit 1 }
"""
        try:
            subprocess.run(self.command + ['-Command', preflight], env=self.env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            raise WorkerError('Could not validate the dedicated Hyper-V VM, checkpoint, or guest credential.') from None

    def __call__(self, directory, version):
        if not UNITY_VERSION.fullmatch(version):
            raise BuildError('version', 'Unsupported Unity version.')
        try:
            with (directory / 'worker.log').open('wb') as log:
                result = subprocess.run(self.command + ['-File', str(self.script), '-JobDir', str(directory),
                                                        '-Version', version, '-TimeoutSeconds', str(self.timeout)],
                                        env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                        timeout=self.timeout + 900, check=False)
        except (subprocess.TimeoutExpired, OSError):
            raise BuildError('worker', 'Hyper-V worker could not finish. See worker.log.') from None
        if result.returncode:
            raise BuildError('worker', 'Hyper-V worker failed. See worker.log.')
        try:
            return json.loads((directory / 'result.json').read_text(encoding='utf-8-sig'))
        except (ValueError, OSError):
            raise BuildError('worker', 'Missing or invalid worker result.') from None


def main():
    try:
        try:
            limit = int(os.environ.get('UNITY_MAX_UPLOAD_MIB', '2048'))
            timeout = int(os.environ.get('UNITY_BUILD_TIMEOUT_SECONDS', '3600'))
        except ValueError:
            raise WorkerError('Unity source size and build timeout must be integers.') from None
        if limit <= 0:
            raise WorkerError('UNITY_MAX_UPLOAD_MIB must be positive.')
        worker = Worker(os.environ.get('UNITY_PORTAL_URL', ''), os.environ.get('UNITY_WORKER_TOKEN', ''),
                        HyperVExecutor(timeout), max_source_bytes=limit * CHUNK_SIZE)
        delay = 2
        while True:
            try:
                handled = worker.run_once()
            except TemporaryFailure as error:
                print(error, file=sys.stderr, flush=True)
                time.sleep(delay)
                delay = min(delay * 2, 30)
            else:
                delay = 2
                if not handled:
                    time.sleep(delay)
    except KeyboardInterrupt:
        return 0
    except WorkerError as error:
        print(error, file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
