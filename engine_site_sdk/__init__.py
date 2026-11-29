"""Publish prebuilt Unity, Godot, and Unreal games from a website backend."""

import os

from unity_site_sdk import UnityAPIError as EngineAPIError, _JobsClient

__all__ = ['EngineClient', 'EngineAPIError']


class EngineClient(_JobsClient):
    """Call the engine gateway with the user ID from a verified website session."""

    _jobs_path = '/api/v1/jobs'
    _service_name = 'engine job service'

    def submit(
        self,
        user_id: str,
        source_zip: str | os.PathLike,
        *,
        engine: str,
        entry: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        """Stream a prebuilt ZIP and return the queued job.

        For Unreal, pass the executable path inside the ZIP as plain text.
        Pass project_id to publish a new build for an existing project.
        """
        if engine not in ('unity', 'godot', 'unreal'):
            raise ValueError('Expected engine to be unity, godot, or unreal.')
        if engine == 'unreal' and not entry:
            raise ValueError('An executable entry is required for Unreal.')

        parameters = {'engine': engine, 'kind': 'prebuilt'}
        if entry is not None:
            parameters['entry'] = entry
        if project_id is not None:
            parameters['projectId'] = project_id
        return self._submit_zip(user_id, source_zip, **parameters)
