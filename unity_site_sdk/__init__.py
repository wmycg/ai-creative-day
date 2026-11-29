"""Remote Unity Web builds for website backends, using only the standard library."""

from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urlsplit

__all__ = ['UnityClient', 'UnityAPIError']


class UnityAPIError(RuntimeError):
    """Service or transport failure; rejected ZIPs can include a job record."""

    def __init__(self, message, *, status=None, job=None):
        super().__init__(message)
        self.status = status
        self.job = job


class _JobsClient:
    """Call from your website backend with the user ID from its verified session.

    Keep the site token on the backend. Do not accept user_id from an upload form.
    Each request has its own connection and never follows redirects.
    """

    _service_name = 'Unity build service'

    def __init__(self, origin: str, token: str, *, timeout: float = 60):
        url = urlsplit(origin)
        if (not url.hostname or url.username is not None or url.path not in ('', '/')
                or url.query or url.fragment or not (
                    url.scheme == 'https' or url.scheme == 'http'
                    and url.hostname in ('localhost', '127.0.0.1', '::1'))):
            raise ValueError('Use an HTTPS service origin. HTTP is only supported on loopback.')
        if not re.fullmatch(r'[!-~]{24,256}', token):
            raise ValueError('Invalid site token.')
        self._connect = HTTPSConnection if url.scheme == 'https' else HTTPConnection
        self._host, self._port = url.hostname, url.port
        self._token = token
        self._timeout = timeout

    @contextmanager
    def _request(self, method, path, user_id, *, body=None, size=None, expected=200):
        if not re.fullmatch(r'[A-Za-z0-9_.:@-]{1,128}', user_id):
            raise ValueError('Use a stable ASCII user ID from the authenticated website session.')
        headers = {'Authorization': 'Bearer ' + self._token, 'X-Unity-User': user_id}
        if size is not None:
            headers.update({'Content-Length': str(size), 'Content-Type': 'application/zip'})
        connection = self._connect(self._host, self._port, timeout=self._timeout)
        try:
            connection.request(method, self._jobs_path + path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status != expected:
                payload = {}
                try:
                    parsed = json.loads(response.read(64 * 1024))
                    if isinstance(parsed, dict):
                        payload = parsed
                except (ValueError, RecursionError):
                    pass
                raise UnityAPIError(payload.get('error') or f'HTTP {response.status}', status=response.status,
                                    job=payload.get('job'))
        except (HTTPException, OSError) as error:
            connection.close()
            raise UnityAPIError(f'Could not reach the {self._service_name}: {error}') from error
        except BaseException:
            connection.close()
            raise
        try:
            yield response
        except (HTTPException, TimeoutError, ConnectionError) as error:
            raise UnityAPIError(f'Incomplete response from the {self._service_name}: {error}') from error
        finally:
            connection.close()

    @staticmethod
    def _job_path(job_id):
        if not re.fullmatch(r'[a-f0-9]{32}', job_id):
            raise ValueError('Invalid job ID.')
        return '/' + job_id

    def _json(self, response, key):
        try:
            return json.loads(response.read(4 * 1024 * 1024))[key]
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            raise UnityAPIError(f'Invalid response from the {self._service_name}.', status=response.status) from error

    def _submit_zip(self, user_id, archive, **parameters):
        path = Path(archive)
        if path.suffix.lower() != '.zip':
            raise ValueError('Expected a ZIP file.')
        with path.open('rb') as source:
            query = '?' + urlencode({'name': path.name, **parameters})
            with self._request('POST', query, user_id, body=source, size=os.fstat(source.fileno()).st_size,
                               expected=202) as response:
                return self._json(response, 'job')

    def get_job(self, user_id: str, job_id: str) -> dict:
        """Return the job record, including its playUrl when published."""
        with self._request('GET', self._job_path(job_id), user_id) as response:
            return self._json(response, 'job')

    def list_jobs(self, user_id: str) -> list[dict]:
        """Return recent jobs belonging to this authenticated user."""
        with self._request('GET', '', user_id) as response:
            return self._json(response, 'jobs')

    def read_log(self, user_id: str, job_id: str) -> str:
        """Return the bounded diagnostic log for a job."""
        with self._request('GET', self._job_path(job_id) + '/log', user_id) as response:
            return response.read(1024 * 1024).decode('utf-8', errors='replace')


class UnityClient(_JobsClient):
    """Submit Unity Web builds from your website backend."""

    _jobs_path = '/api/site/jobs'

    def submit(self, user_id: str, source_zip: str | os.PathLike) -> dict:
        """Stream an original Unity project ZIP and return the queued job."""
        return self._submit_zip(user_id, source_zip, kind='project')

    def submit_web(self, user_id: str, web_zip: str | os.PathLike) -> dict:
        """Publish an exported Unity Web ZIP without scheduling a Unity build."""
        return self._submit_zip(user_id, web_zip, kind='web')

    def download_artifact(self, user_id: str, job_id: str, destination: str | os.PathLike) -> Path:
        """Stream a published Web ZIP; replace destination only after a complete download."""
        target = Path(destination)
        temporary = None
        try:
            with self._request('GET', self._job_path(job_id) + '/artifact', user_id) as response:
                size = response.length
                if size is None or size <= 0:
                    raise UnityAPIError('Invalid artifact content length.', status=response.status)
                with NamedTemporaryFile(dir=target.parent, delete=False) as output:
                    temporary = Path(output.name)
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                    if output.tell() != size:
                        raise UnityAPIError('Artifact transfer ended early.', status=response.status)
            temporary.replace(target)
            return target
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
