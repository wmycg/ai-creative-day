"""Build an original Unity 6.3 LTS ZIP into a browser-playable directory."""
import argparse
import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .archive import ArchiveError, extract_web, inspect_project


class BuildError(RuntimeError):
    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class BuildResult:
    engine_version: str
    artifact_dir: Path
    entry_point: str
    runtime: str
    logs: tuple[Path, ...]


def build_unity_web(source_zip, output_dir, *, engine_version=None, timeout=3600):
    """Build a ZIP on a Windows build host. output_dir must not exist yet."""
    source = Path(source_zip).resolve()
    directory = Path(output_dir).resolve()
    validate_timeout(timeout)
    try:
        info = inspect_project(source)
        check_version(info.version, engine_version)
        directory.mkdir(parents=True)
        try:
            shutil.copyfile(source, directory / 'source.zip')
            artifact = build_artifact(directory, info.version, timeout)
        finally:
            (directory / 'source.zip').unlink(missing_ok=True)
            (directory / 'build.zip').unlink(missing_ok=True)
    except ArchiveError as error:
        raise BuildError(error.stage, str(error)) from error
    except OSError as error:
        raise BuildError('worker', str(error)) from error
    return BuildResult(info.version, artifact, 'index.html', 'web', build_logs(directory))


def build_logs(directory):
    return tuple(path for name in ('worker.log', 'guest.log', 'editor.log')
                 if (path := directory / name).is_file())


def validate_timeout(timeout):
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise BuildError('worker', 'Build timeout must be an integer between 1 and 86400 seconds.')


def check_version(actual, requested):
    if requested is not None and actual != requested:
        raise BuildError('version', f'Project requires Unity {actual}, not {requested}.')


def build_artifact(directory, version, timeout, advance=lambda stage: None):
    validate_timeout(timeout)
    advance('worker')
    if os.name != 'nt':
        raise BuildError('worker', 'Unity builds require a Windows Hyper-V host.')
    missing = [key for key in ('UNITY_VM_NAME', 'UNITY_VM_CHECKPOINT', 'UNITY_VM_CREDENTIAL')
               if not os.environ.get(key)]
    if missing:
        raise BuildError('worker', 'Missing Hyper-V worker configuration: ' + ', '.join(missing))
    script = Path(__file__).with_name('hyperv.ps1')
    try:
        with (directory / 'worker.log').open('wb') as log:
            result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-File', str(script),
                                     '-JobDir', str(directory), '-Version', version,
                                     '-TimeoutSeconds', str(timeout)], stdout=log, stderr=subprocess.STDOUT,
                                    timeout=timeout + 900, check=False)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise BuildError('worker', f'Hyper-V worker could not finish: {error}') from error
    if result.returncode:
        raise BuildError('worker', 'Hyper-V worker failed; see worker.log for details.')
    try:
        report = json.loads((directory / 'result.json').read_text(encoding='utf-8-sig'))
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
    artifact = directory / 'web'
    try:
        extract_web(directory / 'build.zip', artifact)
    except ArchiveError:
        shutil.rmtree(artifact, ignore_errors=True)
        raise
    return artifact


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source_zip', type=Path)
    parser.add_argument('output_dir', type=Path, help='A new result directory.')
    parser.add_argument('--engine-version', help='Require this exact editor version.')
    parser.add_argument('--timeout', type=int, default=3600)
    args = parser.parse_args()
    try:
        result = build_unity_web(args.source_zip, args.output_dir, engine_version=args.engine_version,
                                 timeout=args.timeout)
    except (ArchiveError, BuildError, OSError) as error:
        print(json.dumps({'ok': False, 'stage': getattr(error, 'stage', 'worker'), 'error': str(error)}))
        return 1
    print(json.dumps({'ok': True, **asdict(result)}, default=os.fspath))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
