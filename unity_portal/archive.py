import json
import re
import shutil
import stat
import zipfile
import zlib
from dataclasses import dataclass


UNITY_VERSION = re.compile(r"6000\.3\.\d{1,5}f\d{1,3}\Z")
PROJECT_VERSION = ("ProjectSettings", "ProjectVersion.txt")
MANIFEST = ("Packages", "manifest.json")
MAX_FILES = 100_000
MAX_EXPANDED = 24 * 1024**3
METADATA_LIMIT = 1024 * 1024
CACHES = {"library", "temp", "logs", "obj", "usersettings", ".git", ".vs"}
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])$", re.I)


class ArchiveError(ValueError):
    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class ProjectInfo:
    version: str
    root: tuple[str, ...]


def safe_parts(name):
    parts = tuple(name.rstrip('/').split('/'))
    if any(
        not part or len(part.encode('utf-16-le')) > 510 or part[-1] in '. '
        or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
        or RESERVED.fullmatch(part.split('.')[0].rstrip())
        for part in parts
    ) or name.endswith('//'):
        raise ArchiveError('archive', f'Invalid Windows ZIP path: {name!r}')
    return parts


def _entries(bundle):
    entries = bundle.infolist()
    if len(entries) > MAX_FILES or sum(item.file_size for item in entries) > MAX_EXPANDED:
        raise ArchiveError('archive', 'ZIP exceeds the expanded size or entry limit.')
    records = {}
    directories = {}
    for item in entries:
        parts = safe_parts(item.orig_filename)
        mode = stat.S_IFMT(item.external_attr >> 16)
        if (mode not in (0, stat.S_IFREG, stat.S_IFDIR) or item.external_attr & 0x400
                or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ArchiveError('archive', 'ZIP contains links, reparse points, encryption or unsupported compression.')
        folded = tuple(part.casefold() for part in parts)
        if folded in records:
            raise ArchiveError('archive', f'Duplicate ZIP path: {item.filename}')
        records[folded] = parts, item
        for i in range(1, len(parts) + int(item.is_dir())):
            prefix, original = folded[:i], parts[:i]
            if directories.setdefault(prefix, original) != original:
                raise ArchiveError('archive', f'Conflicting directory names: {item.filename}')
    for folded, (_, item) in records.items():
        if not item.is_dir() and folded in directories:
            raise ArchiveError('archive', f'ZIP path is both a file and a directory: {item.filename}')
    return {parts: item for parts, item in records.values() if not item.is_dir()}


def _metadata(bundle, entries, path, stage):
    item = entries.get(path)
    if item is None or item.file_size > METADATA_LIMIT:
        raise ArchiveError(stage, f'{"/".join(path[-2:])} is missing or oversized.')
    try:
        return bundle.read(item).decode('utf-8-sig')
    except UnicodeError as error:
        raise ArchiveError(stage, 'Unity metadata is not valid UTF-8.') from error


def _project(bundle):
    entries = _entries(bundle)
    roots = [parts[:-2] for parts in entries if parts[-2:] == PROJECT_VERSION]
    if len(roots) != 1:
        raise ArchiveError('archive', 'Expected exactly one Unity project (ProjectSettings/ProjectVersion.txt).')
    root = roots[0]
    if not any(parts[:len(root)+1] == (*root, 'Assets') and len(parts) > len(root)+1 for parts in entries):
        raise ArchiveError('archive', 'The Unity project is missing Assets content.')
    raw = _metadata(bundle, entries, root + PROJECT_VERSION, 'version').replace('\r\n', '\n')
    version = re.search(r'^m_EditorVersion:[ \t]*(\S+)[ \t]*$', raw, re.MULTILINE)
    if not version or not UNITY_VERSION.fullmatch(version[1]):
        found = version[1] if version else 'unknown'
        raise ArchiveError('version', f'Unity 6.3 LTS (6000.3.xfx) required; project version: {found}.')
    try:
        manifest = json.loads(_metadata(bundle, entries, root + MANIFEST, 'packages'))
    except (ValueError, RecursionError) as error:
        if isinstance(error, ArchiveError):
            raise
        raise ArchiveError('packages', 'Packages/manifest.json is invalid JSON.') from error
    if not isinstance(manifest, dict) or not isinstance(manifest.get('dependencies', {}), dict):
        raise ArchiveError('packages', 'Packages/manifest.json must contain a dependencies object.')
    for name, dependency in manifest.get('dependencies', {}).items():
        if not isinstance(dependency, str):
            raise ArchiveError('packages', f'Invalid dependency: {name}')
        if dependency.startswith('file:'):
            local = dependency[5:]
            parts = local[3:].split('/') if local.startswith('../') else ['Packages', *local.split('/')]
            if any(part in ('', '..', '.') or ':' in part or '\\' in part or '%' in part for part in parts):
                raise ArchiveError('packages', f'Local dependency must be inside the project: {name}')
            full = root + tuple(parts)
            if full not in entries and (*full, 'package.json') not in entries:
                raise ArchiveError('packages', f'Local dependency is missing from the ZIP: {name}')
    return ProjectInfo(version[1], root), entries


def inspect_project(path):
    try:
        with zipfile.ZipFile(path) as bundle:
            return _project(bundle)[0]
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, OSError) as error:
        raise ArchiveError('archive', f'Cannot read Unity ZIP: {error}') from error


def extract_project(path, project_dir):
    project_dir.mkdir()
    try:
        with zipfile.ZipFile(path) as bundle:
            info, entries = _project(bundle)
            for parts, item in entries.items():
                relative = parts[len(info.root):]
                if parts[:len(info.root)] != info.root or not relative or relative[0].casefold() in CACHES:
                    continue
                target = project_dir.joinpath(*relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(item) as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
            return info
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, OSError) as error:
        raise ArchiveError('archive', f'Cannot extract Unity ZIP: {error}') from error


def extract_web(path, target, *, unity_export=False):
    target.mkdir()
    try:
        with zipfile.ZipFile(path) as bundle:
            entries = _entries(bundle)
            if unity_export:
                suffixes = ('.loader.js', '.framework.js', '.wasm', '.data')
                build_assets = {}
                for parts in entries:
                    if len(parts) > 1 and parts[-2] == 'Build':
                        name = re.sub(r'\.(gz|br|unityweb)$', '', parts[-1].lower())
                        build_assets.setdefault(parts[:-2], set()).update(
                            suffix for suffix in suffixes if name.endswith(suffix))
                roots = [root for root, assets in build_assets.items()
                         if len(assets) == len(suffixes) and (*root, 'index.html') in entries]
                if len(roots) != 1:
                    raise ArchiveError('artifact', 'Expected one Unity Web export with index.html and Build loader, framework, Wasm and data.')
                root = roots[0]
                entries = {parts[len(root):]: item for parts, item in entries.items() if parts[:len(root)] == root}
            for parts, item in entries.items():
                output_path = target.joinpath(*parts)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(item) as source, output_path.open('xb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
    except (ArchiveError, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, OSError) as error:
        raise ArchiveError('artifact', f'Invalid Web artifact: {error}') from error
    if not (target / 'index.html').is_file():
        raise ArchiveError('artifact', 'Web artifact is missing index.html.')
