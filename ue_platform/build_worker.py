"""Windows UE build node. Run projects only on a dedicated, isolated build host."""

import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlencode, urlsplit
import zipfile


_CHUNK = 1024 * 1024
_MAX_SOURCE = 32 * 1024**3
_MAX_EXTRACTED = 64 * 1024**3
_MAX_MEMBERS = 100_000
_REPARSE = 0x400
_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)


class BuildError(Exception):
    pass


class LeaseLost(BuildError):
    pass


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


def _require_directory(path):
    info = path.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise BuildError("expected a real directory, not a link or reparse point")


def extract_zip(zip_path, dest, *, check=lambda: None):
    """Extract into a new or empty directory with no concurrent writers."""
    dest = Path(dest).absolute()
    if ".." in dest.parts:
        raise BuildError("extraction destination must not contain '..'")
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        if len(members) > _MAX_MEMBERS:
            raise BuildError("ZIP contains too many members")
        entries = {}
        files = []
        total = 0
        for member in members:
            check()
            name = member.orig_filename
            is_dir = name.endswith("/")
            parts = (name[:-1] if is_dir else name).split("/")
            for part in parts:
                if (not part or part in {".", ".."} or part[-1] in " ."
                        or any(ord(c) < 32 or c in '\\:<>"|?*' for c in part)
                        or _DEVICES.fullmatch(part.split(".", 1)[0].rstrip(" "))):
                    raise BuildError("ZIP contains an unsafe Windows path")
            kind = stat.S_IFMT(member.external_attr >> 16)
            if (kind not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                    or member.external_attr & _REPARSE
                    or (not is_dir and member.external_attr & 0x10)
                    or member.flag_bits & 1 or (is_dir and member.file_size)):
                raise BuildError("ZIP contains a link, special file or encrypted member")
            total += member.file_size
            if total > _MAX_EXTRACTED:
                raise BuildError("ZIP exceeds the extracted size limit")
            for depth in range(1, len(parts) + 1):
                spelling = tuple(parts[:depth])
                key = tuple(p.casefold() for p in spelling)
                explicit = depth == len(parts)
                directory = is_dir or not explicit
                old = entries.get(key)
                if old is not None:
                    if old[:2] != (spelling, directory) or (old[2] and explicit):
                        raise BuildError("ZIP contains duplicate or conflicting paths")
                    if not explicit:
                        continue
                entries[key] = (spelling, directory, explicit)
            if not is_dir:
                files.append((member, dest.joinpath(*parts)))

        for parent in reversed(dest.parents):
            parent.mkdir(exist_ok=True)
            _require_directory(parent)
        dest.mkdir(exist_ok=True)
        _require_directory(dest)
        if any(dest.iterdir()):
            raise BuildError("extraction destination is not empty")
        for parts, directory, _ in sorted(entries.values(), key=lambda entry: len(entry[0])):
            check()
            if directory:
                dest.joinpath(*parts).mkdir()
        for member, target in files:
            check()
            with archive.open(member) as source, target.open("xb") as sink:
                _copy(source, sink, check, member.file_size)


def _copy(source, sink, check, limit=None):
    total = 0
    while True:
        check()
        chunk = source.read(_CHUNK)
        if not chunk:
            return total
        total += len(chunk)
        if limit is not None and total > limit:
            raise BuildError("stream exceeds its size limit")
        sink.write(chunk)


class Control:
    def __init__(self, address, token, node, timeout):
        url = urlsplit(address)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or any(ord(c) < 33 for c in url.path)):
            raise BuildError("UE_CONTROL must be an HTTP(S) base URL without credentials or query")
        for value in (token, node):
            if not value or any(not 33 <= ord(c) <= 126 for c in value):
                raise BuildError("invalid node token or node ID")
        self.url = url
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {token}", "X-Node-Id": node}

    def request(self, method, route, *, payload=None, download=None, upload=None,
                expect_json=False, check=lambda: None):
        cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.url.hostname, self.url.port, timeout=self.timeout)
        headers = self.headers.copy()
        endpoint = self.url.path.rstrip("/") + route
        try:
            check()
            if upload is not None:
                with upload.open("rb") as stream:
                    headers.update({"Content-Type": "application/octet-stream",
                                    "Content-Length": str(os.fstat(stream.fileno()).st_size)})
                    conn.putrequest(method, endpoint)
                    for name, value in headers.items():
                        conn.putheader(name, value)
                    conn.endheaders()
                    while True:
                        check()
                        data = stream.read(_CHUNK)
                        if not data:
                            break
                        conn.send(data)
            else:
                body = None
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                    body = json.dumps(payload).encode("utf-8")
                conn.request(method, endpoint, body=body, headers=headers)
            with conn.getresponse() as response:
                if response.status == 409:
                    raise LeaseLost("control server reported a conflict")
                if not 200 <= response.status < 300:
                    raise BuildError(f"control server returned HTTP {response.status}")
                if download is not None:
                    expected = response.length
                    if expected is not None and expected > _MAX_SOURCE:
                        raise BuildError("source ZIP exceeds the download size limit")
                    with download.open("xb") as stream:
                        count = _copy(response, stream, check, _MAX_SOURCE)
                    if expected is not None and count != expected:
                        raise BuildError("incomplete source download")
                elif expect_json:
                    raw = response.read(65537)
                    if len(raw) > 65536:
                        raise BuildError("control response is too large")
                    result = json.loads(raw)
                    if not isinstance(result, dict):
                        raise BuildError("invalid control response")
                    return result
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise BuildError(f"control request failed ({type(exc).__name__})") from None
        finally:
            conn.close()


class JobLease:
    def __init__(self, control, job, interval, timeout):
        job_id = job.get("id")
        self.lease = job.get("lease")
        if (type(job_id) not in (int, str) or str(job_id) in {"", ".", ".."}
                or not isinstance(self.lease, str) or not self.lease):
            raise BuildError("claimed job is missing a valid id or lease")
        self.control = control
        self.route = "/node/build/" + quote(str(job_id), safe="")
        self.query = "?" + urlencode({"lease": self.lease})
        self.interval = interval
        self.deadline = time.monotonic() + timeout
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.valid_until = 0.0

    def _beat(self):
        started = time.monotonic()
        result = self.control.request("POST", self.route + "/heartbeat",
                                      payload={"lease": self.lease}, expect_json=True)
        if result.get("ok") is not True:
            raise LeaseLost("heartbeat was not acknowledged")
        self.valid_until = started + self.interval + self.control.timeout

    def _heartbeat(self):
        while not self.stop.wait(self.interval):
            try:
                self._beat()
            except BuildError:
                self.lost.set()
                return

    def __enter__(self):
        self._beat()
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=self.control.timeout + 1)

    def check_lease(self):
        if self.lost.is_set() or time.monotonic() >= self.valid_until:
            self.lost.set()
            raise LeaseLost("build lease lost or heartbeat expired")

    def check(self):
        self.check_lease()
        if time.monotonic() >= self.deadline:
            raise BuildError("build job timed out")

    def transfer(self, method, route, **kwargs):
        return self.control.request(method, self.route + route + self.query, **kwargs)

    def finish(self, **result):
        self.control.request("POST", self.route + "/finish", check=self.check_lease,
                             payload={"lease": self.lease, **result})


def _verify_engine(root):
    engine = root / "Engine"
    with (engine / "Build" / "Build.version").open(encoding="utf-8-sig") as stream:
        version = json.load(stream)
    keys = ("MajorVersion", "MinorVersion", "PatchVersion")
    if not isinstance(version, dict) or any(type(version.get(k)) is not int for k in keys):
        raise BuildError("invalid fields in Engine/Build/Build.version")
    if tuple(version[k] for k in keys) != (5, 8, 3):
        raise BuildError("UE_ROOT must point to Unreal Engine 5.8.3")
    uat = engine / "Build" / "BatchFiles" / "RunUAT.bat"
    for required in (uat, engine / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe",
                     engine / "Plugins" / "Media" / "PixelStreaming2" / "PixelStreaming2.uplugin"):
        if not required.is_file():
            raise BuildError(f"UE installation is missing {required.name}")
    return uat


def _prepare_project(source, check):
    projects = []
    for parent, _, filenames in os.walk(source, onerror=_raise):
        check()
        projects.extend(Path(parent) / name for name in filenames if name.lower().endswith(".uproject"))
    if len(projects) != 1:
        raise BuildError("source ZIP must contain exactly one .uproject")
    project = projects[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", project.stem):
        raise BuildError("project name must be a valid Unreal identifier")
    # A project-local plugin must not shadow the installed engine plugin.
    plugin_dir = project.parent / "Plugins"
    if plugin_dir.is_dir():
        for parent, _, filenames in os.walk(plugin_dir, onerror=_raise):
            check()
            if any(name.casefold() == "pixelstreaming2.uplugin" for name in filenames):
                raise BuildError("a project plugin shadows the engine's PixelStreaming2 plugin")
    with project.open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    plugins = data.get("Plugins", []) if isinstance(data, dict) else None
    if not isinstance(plugins, list) or any(not isinstance(p, dict) for p in plugins):
        raise BuildError("invalid Plugins list in .uproject")
    association = data.get('EngineAssociation', '')
    if not isinstance(association, str):
        raise BuildError('invalid EngineAssociation in .uproject')
    if re.fullmatch(r'\d+(?:\.\d+){0,2}', association) and association not in {'5.8', '5.8.3'}:
        raise BuildError(f'project declares Unreal {association}; expected 5.8 or 5.8.3')
    if data.get("AdditionalPluginDirectories"):
        raise BuildError("additional project plugin directories are not supported")
    data["Plugins"] = [p for p in plugins
                       if str(p.get("Name", "")).casefold() not in {"pixelstreaming", "pixelstreaming2"}]
    data["Plugins"] += [{"Name": "PixelStreaming", "Enabled": False},
                        {"Name": "PixelStreaming2", "Enabled": True}]
    with project.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return project


def _raise(error):
    raise error


# Only these host OS/toolchain values reach UAT; never forward node/proxy credentials.
_TOOL_ENV = frozenset("""
    SYSTEMROOT WINDIR SYSTEMDRIVE PATH PATHEXT PROGRAMFILES PROGRAMFILES(X86)
    PROGRAMW6432 COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432
    PROGRAMDATA ALLUSERSPROFILE USERPROFILE HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA
    USERNAME COMPUTERNAME PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER
    NUMBER_OF_PROCESSORS OS PUBLIC DOTNET_ROOT VSINSTALLDIR VCINSTALLDIR
    VCTOOLSINSTALLDIR WINDOWSSDKDIR WINDOWSSDKVERSION UNIVERSALCRTSDKDIR
    UCRTVERSION INCLUDE LIB LIBPATH
""".split())
# The command is constant. cmd expands only these separately validated path values.
_UAT_COMMAND = (
    '""%BUILD_UAT%" BuildCookRun -project="%BUILD_PROJECT%" -platform=Win64 '
    '-clientconfig=Shipping -build -cook -stage -pak -package -archive '
    '-archivedirectory="%BUILD_ARCHIVE%" -nop4 -unattended -utf8output"'
)


def _run_uat(uat, project, output, work, log, check):
    from ctypes import wintypes as w

    env = {key.upper(): value for key, value in os.environ.items() if key.upper() in _TOOL_ENV}
    system = Path(env["SYSTEMROOT"]) / "System32"
    cmd = system / "cmd.exe"
    scratch = work / "tmp"
    scratch.mkdir()
    paths = {"BUILD_UAT": uat, "BUILD_PROJECT": project, "BUILD_ARCHIVE": output,
             "TEMP": scratch, "TMP": scratch}
    for key, path in paths.items():
        # Batch files can expand their arguments again. Reject shell metacharacters up front.
        if any(c in '"%!?&|<>^()' or ord(c) < 32 for c in str(path)):
            raise BuildError("build paths must not contain cmd metacharacters")
        env[key] = str(path)
    env["COMSPEC"] = str(cmd)

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("active_processes", w.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
                    ("memory", ctypes.c_size_t * 4)]

    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, w.LPCWSTR)
    k32.CreateJobObjectW.restype = w.HANDLE
    k32.SetInformationJobObject.argtypes = (w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD)
    k32.SetInformationJobObject.restype = w.BOOL
    k32.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    k32.OpenProcess.restype = w.HANDLE
    k32.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    k32.AssignProcessToJobObject.restype = w.BOOL
    k32.CloseHandle.argtypes = (w.HANDLE,)
    k32.CloseHandle.restype = w.BOOL
    ntdll.NtResumeProcess.argtypes = (w.HANDLE,)
    ntdll.NtResumeProcess.restype = w.LONG

    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    proc = None
    assigned = False
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        check()
        log.flush()
        proc = subprocess.Popen(
            f'"{cmd}" /d /v:off /s /c ' + _UAT_COMMAND,
            executable=str(cmd), shell=False, cwd=work, env=env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=0x00000004 | subprocess.CREATE_NO_WINDOW,  # CREATE_SUSPENDED
        )
        handle = k32.OpenProcess(0x0100 | 0x0001 | 0x0800, False, proc.pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not k32.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            assigned = True
            check()
            if ntdll.NtResumeProcess(handle) != 0:
                raise BuildError("could not resume RunUAT inside the Windows job")
        finally:
            k32.CloseHandle(handle)
        while True:
            check()
            try:
                code = proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                continue
            if code:
                raise BuildError(f"RunUAT exited with code {code}")
            return
    finally:
        k32.CloseHandle(job)
        if proc is not None:
            if not assigned and proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


def _package(output, project_name, target, check):
    _require_directory(output)
    files = []
    for parent, dirs, names in os.walk(output, onerror=_raise):
        check()
        for name in dirs:
            _require_directory(Path(parent) / name)
        for name in names:
            path = Path(parent) / name
            info = path.lstat()
            if _is_link(info) or not stat.S_ISREG(info.st_mode):
                raise BuildError("archive output contains a link or special file")
            files.append((path.relative_to(output), path))
    # Prefer the UE bootstrap; prerequisites, crash reporter and the shipping binary
    # behind a bootstrap are not alternate entry points for that same package.
    project = project_name.casefold()
    launcher = project + ".exe"
    shipping = {launcher, project + "-win64-shipping.exe"}
    bootstraps = []
    binaries = []
    for relative, _ in files:
        parts = tuple(p.casefold() for p in relative.parts)
        if len(parts) in (1, 2) and parts[-1] == launcher and (len(parts) == 1 or parts[0] == "windows"):
            bootstraps.append(relative)
        if (len(parts) in (4, 5) and parts[-4:-1] == (project, "binaries", "win64")
                and parts[-1] in shipping and (len(parts) == 4 or parts[0] == "windows")):
            binaries.append(relative)
    candidates = bootstraps or binaries
    if (len(candidates) != 1 or (bootstraps and any(
            binary.parts[:-4] != bootstraps[0].parts[:-1] for binary in binaries))):
        raise BuildError("archive does not contain a unique main executable")
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for relative, path in sorted(files):
            check()
            with path.open("rb") as stream, archive.open(relative.as_posix(), "w", force_zip64=True) as sink:
                _copy(stream, sink, check)
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        while True:
            check()
            data = stream.read(_CHUNK)
            if not data:
                break
            digest.update(data)
    return candidates[0].as_posix(), digest.hexdigest()


def _build(lease, uat, work):
    phase = "source"
    result = {"success": False}
    source_zip = work / "source.zip"
    source = work / "source"
    output = work / "archive"
    artifact = work / "artifact.zip"
    log_path = work / "build.log"
    with log_path.open("wb", buffering=0) as log:
        def note(message):
            line = f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] [{phase}] {message}"
            log.write((line + "\n").encode("utf-8", errors="backslashreplace"))
            print(line, file=sys.stderr, flush=True)

        try:
            note("downloading source")
            lease.transfer("GET", "/source", download=source_zip, check=lease.check)
            phase = "extract"
            note("extracting source ZIP")
            extract_zip(source_zip, source, check=lease.check)
            source_zip.unlink()
            phase = "prepare"
            note("enabling engine PixelStreaming2 in the project copy")
            project = _prepare_project(source, lease.check)
            output.mkdir()
            phase = "build"
            note("running UE 5.8.3 BuildCookRun for Win64 Shipping")
            _run_uat(uat, project, output, work, log, lease.check)
            phase = "package"
            note("selecting the launcher, compressing the archive and hashing the ZIP")
            entry, sha256 = _package(output, project.stem, artifact, lease.check)
            phase = "upload"
            note("uploading artifact")
            lease.transfer("PUT", "/artifact", upload=artifact, check=lease.check)
            lease.check()
            phase = "complete"
            note("artifact uploaded")
            result = {"success": True, "entry": entry, "sha256": sha256}
        except LeaseLost:
            note("lease lost; abandoning job")
            raise
        except (BuildError, OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            note(f"failed: {exc}")

    try:
        lease.transfer("PUT", "/log", upload=log_path, check=lease.check_lease)
    except LeaseLost:
        raise
    except BuildError as exc:
        print(f"log upload failed: {exc}", file=sys.stderr, flush=True)
        if result["success"]:
            phase, result = "log", {"success": False}
    lease.finish(phase=phase, **result)


def _seconds(name, default):
    value = int(os.environ.get(name, default))
    if value <= 0:
        raise BuildError(f"{name} must be a positive number of seconds")
    return value


def main():
    try:
        if sys.platform != "win32":
            raise BuildError("the UE build worker requires Windows")
        uat = _verify_engine(Path(os.environ["UE_ROOT"]).resolve(strict=True))
        control = Control(os.environ["UE_CONTROL"], os.environ["UE_NODE_TOKEN"],
                          os.environ["UE_NODE_ID"], _seconds("UE_HTTP_TIMEOUT", 15))
        interval = _seconds("UE_HEARTBEAT_INTERVAL", 10)
        timeout = _seconds("UE_BUILD_TIMEOUT", 7200)
        poll = _seconds("UE_POLL_INTERVAL", 5)
        work_root = os.environ.get("UE_WORK_ROOT") or None
        while True:
            try:
                claim = control.request("POST", "/node/build/claim", payload={}, expect_json=True)
                job = claim["job"] if "job" in claim else False
                if job is None:
                    time.sleep(poll)
                    continue
                if not isinstance(job, dict):
                    raise BuildError("invalid claimed job")
                with JobLease(control, job, interval, timeout) as lease:
                    with tempfile.TemporaryDirectory(prefix="ue-build-", dir=work_root) as tmp:
                        _build(lease, uat, Path(tmp).absolute())
            except (BuildError, OSError) as exc:
                print(f"build worker: {exc}", file=sys.stderr, flush=True)
                time.sleep(poll)
    except KeyboardInterrupt:
        return 130
    except (BuildError, OSError, ValueError, KeyError) as exc:
        print(f"build worker configuration error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
