"""Validate and safely extract Windows build ZIPs."""

import lzma
from pathlib import Path
import re
import stat
import struct
import zipfile
import zlib


_CHUNK = 1024 * 1024
_MAX_EXTRACTED = 64 * 1024**3
_MAX_MEMBERS = 100_000
_REPARSE = 0x400
_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)


class ArchiveError(ValueError):
    """An invalid or unsupported archive."""


def _zip_call(action, *args):
    try:
        return action(*args)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError, RuntimeError,
            ValueError, struct.error, lzma.LZMAError, zlib.error) as exc:
        raise ArchiveError("ZIP is corrupt or uses unsupported features") from exc


def _parts(name):
    parts = tuple(name.split("/"))
    for part in parts:
        if (not part or part in {".", ".."} or part[-1] in " ."
                or any(ord(c) < 32 or c in '\\:<>"|?*' for c in part)
                or _DEVICES.fullmatch(part.split(".", 1)[0].rstrip(" "))):
            raise ArchiveError("ZIP contains an unsafe Windows path")
    return parts


def _scan(archive, check):
    members = archive.infolist()
    if len(members) > _MAX_MEMBERS:
        raise ArchiveError("ZIP contains too many members")
    entries = {}
    files = {}
    total = 0
    for member in members:
        check()
        name = member.orig_filename
        is_dir = name.endswith("/")
        parts = _parts(name[:-1] if is_dir else name)
        kind = stat.S_IFMT(member.external_attr >> 16)
        if (kind not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                or member.external_attr & _REPARSE
                or (not is_dir and member.external_attr & 0x10)
                or member.flag_bits & 1 or (is_dir and member.file_size)):
            raise ArchiveError("ZIP contains a link, special file or encrypted member")
        total += member.file_size
        if total > _MAX_EXTRACTED:
            raise ArchiveError("ZIP exceeds the extracted size limit")
        for depth in range(1, len(parts) + 1):
            spelling = parts[:depth]
            key = tuple(p.casefold() for p in spelling)
            explicit = depth == len(parts)
            directory = is_dir or not explicit
            old = entries.get(key)
            if old is not None:
                if old[:2] != (spelling, directory) or (old[2] and explicit):
                    raise ArchiveError("ZIP contains duplicate or conflicting paths")
                if not explicit:
                    continue
            entries[key] = (spelling, directory, explicit)
        if not is_dir:
            files[name] = (member, parts)
    return entries, files


def _require_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE):
        raise ArchiveError("expected a real directory, not a link or reparse point")


def _consume(source, size, *, sink=None, check=lambda: None):
    while True:
        check()
        chunk = _zip_call(source.read, _CHUNK)
        if not chunk:
            if size != 0:
                raise ArchiveError("ZIP member does not match its declared size")
            return
        size -= len(chunk)
        if size < 0:
            raise ArchiveError("ZIP member exceeds its declared size")
        if sink is not None:
            sink.write(chunk)


def extract_zip(zip_path, dest, *, check=lambda: None):
    """Extract into a new or empty directory with no concurrent writers."""
    dest = Path(dest).absolute()
    if ".." in dest.parts:
        raise ArchiveError("extraction destination must not contain '..'")
    with open(zip_path, "rb") as stream, _zip_call(zipfile.ZipFile, stream) as archive:
        entries, files = _scan(archive, check)
        for parent in reversed(dest.parents):
            parent.mkdir(exist_ok=True)
            _require_directory(parent)
        dest.mkdir(exist_ok=True)
        _require_directory(dest)
        if any(dest.iterdir()):
            raise ArchiveError("extraction destination is not empty")
        for parts, directory, _ in sorted(entries.values(), key=lambda entry: len(entry[0])):
            check()
            if directory:
                dest.joinpath(*parts).mkdir()
        for member, parts in files.values():
            check()
            with _zip_call(archive.open, member) as source, dest.joinpath(*parts).open("xb") as sink:
                _consume(source, member.file_size, sink=sink, check=check)


def _read_pe_header(source, size):
    error = "entry is not an x64 PE32+ executable"
    dos = _zip_call(source.read, 64)
    if len(dos) != 64 or dos[:2] != b"MZ":
        raise ArchiveError(error)
    offset, = struct.unpack_from("<I", dos, 60)
    # PE signature and COFF header (24 bytes), then the fixed PE32+ fields (112 bytes).
    if not 64 <= offset <= size - 24 - 112:
        raise ArchiveError(error)
    remaining = offset - 64
    while remaining:
        chunk = _zip_call(source.read, min(remaining, _CHUNK))
        if not chunk:
            raise ArchiveError(error)
        remaining -= len(chunk)
    header = _zip_call(source.read, 26)
    if len(header) != 26 or header[:6] != b"PE\0\0\x64\x86" or header[24:] != b"\x0b\x02":
        raise ArchiveError(error)
    optional_size, = struct.unpack_from("<H", header, 20)
    if not 112 <= optional_size <= size - offset - 24:
        raise ArchiveError(error)
    return offset + len(header)


def validate_artifact(path, entry):
    """Check an exact package-relative Win64 EXE and stream all ZIP members for CRC."""
    if not isinstance(entry, str):
        raise ArchiveError("entry must be a relative .exe path")
    filename = _parts(entry)[-1]
    if len(filename) <= 4 or not filename.lower().endswith(".exe"):
        raise ArchiveError("entry must be a relative .exe path")
    with open(path, "rb") as stream, _zip_call(zipfile.ZipFile, stream) as archive:
        _, files = _scan(archive, lambda: None)
        if entry not in files:
            raise ArchiveError("entry does not exactly match a regular ZIP member")
        executable, _ = files[entry]
        for member in archive.infolist():
            with _zip_call(archive.open, member) as source:
                size = member.file_size
                if member is executable:
                    size -= _read_pe_header(source, size)
                _consume(source, size)
