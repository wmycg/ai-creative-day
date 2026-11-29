"""Windows single-slot Pixel Streaming 2 worker. No inbound proxy listener.

Run with Python 3.11+ and aiohttp 3.12+: python -m ue_platform.gpu_worker
Required: UE_CONTROL (HTTPS origin; HTTP only for loopback), UE_NODE_ID,
UE_NODE_TOKEN, UE_GPU_WORK_DIR (persistent, private, local absolute directory),
UE_PS2_ROOT (absolute directory of the pinned signalling release),
UE_PS2_COMMAND (JSON argv, argv[0] an absolute or root-relative .exe),
UE_PS2_PLAYER_PORT and UE_PS2_STREAMER_PORT (distinct TCP ports).
In the signalling argv, literal tokens {host}, {player_port}, {streamer_port}
are replaced with 127.0.0.1 and the configured ports. Use the pinned release's
actual flags/config to bind endpoints to loopback and disable extra listeners;
Windows Firewall must deny external inbound access to the signalling process.
Optional: UE_PS2_PLAYER_PATH and UE_PS2_STREAMER_PATH (default /), UE_GPU_ARGS
(JSON argv appended to the game), UE_PS2_READY_PATTERN (Python regex matching
a streamer-registration log line). Without that pattern, ready is a transport
check, not proof of streamer registration, rendering, or WebRTC connectivity.
"""

import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import threading
from urllib.parse import urlsplit
import uuid

import aiohttp

if __package__:
    from .build_worker import extract_zip
else:
    from build_worker import extract_zip


LOG = logging.getLogger("gpu_worker")
MIB = 1024 * 1024
HTTP_TIMEOUT = 8
HEARTBEAT_INTERVAL = 4
START_TIMEOUT = 105  # server START_TIMEOUT=120, GPU_LEASE=30


class WorkerError(Exception):
    pass


class HttpError(WorkerError):
    def __init__(self, action, status):
        super().__init__(f"{action}: HTTP {status}")
        self.status = status


def argv_env(name, default=None):
    value = json.loads(os.environ.get(name, default) if default is not None else os.environ[name])
    if not isinstance(value, list) or any(not isinstance(x, str) or "\0" in x for x in value):
        raise WorkerError(f"{name} must be a JSON array of argument strings")
    return value


def absolute_dir(name):
    value = Path(os.environ[name])
    if not value.is_absolute():
        raise WorkerError(f"{name} must be an absolute path")
    return value.resolve()


def ws_path(name):
    path = os.getenv(name, "/")
    if not re.fullmatch(r"/(?!/)[A-Za-z0-9/_~.%-]*", path):
        raise WorkerError(f"{name} must be a local WebSocket path")
    return path


@dataclass(frozen=True)
class Config:
    control: str
    node: str
    token: str = field(repr=False)
    work: Path
    root: Path
    signal_argv: list
    game_args: list
    player_port: int
    streamer_port: int
    player_path: str
    streamer_path: str
    ready_pattern: re.Pattern | None

    @classmethod
    def load(cls):
        control = os.environ["UE_CONTROL"]
        url = urlsplit(control)
        if (not url.hostname or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment
                or not (url.scheme == "https" or url.scheme == "http"
                        and url.hostname in {"127.0.0.1", "::1", "localhost"})):
            raise WorkerError("UE_CONTROL must be an HTTPS origin (HTTP only on loopback)")
        node, token = os.environ["UE_NODE_ID"], os.environ["UE_NODE_TOKEN"]
        if not re.fullmatch(r"[\w.-]{1,80}", node) or not re.fullmatch(r"[!-~]+", token):
            raise WorkerError("invalid GPU node ID or bearer token")
        work, root = absolute_dir("UE_GPU_WORK_DIR"), absolute_dir("UE_PS2_ROOT")
        if not root.is_dir() or work == root or work.is_relative_to(root) or root.is_relative_to(work):
            raise WorkerError("use separate signalling and GPU work directories")
        player, streamer = (int(os.environ[k]) for k in ("UE_PS2_PLAYER_PORT", "UE_PS2_STREAMER_PORT"))
        if player == streamer or not all(1 <= p <= 65535 for p in (player, streamer)):
            raise WorkerError("configure distinct, valid PS2 ports")
        args = argv_env("UE_PS2_COMMAND")
        if not args:
            raise WorkerError("UE_PS2_COMMAND must include a signalling executable")
        args = [a.replace("{host}", "127.0.0.1").replace("{player_port}", str(player))
                .replace("{streamer_port}", str(streamer)) for a in args]
        program = (root / args[0]).resolve()
        if program.suffix.lower() != ".exe" or not program.is_file():
            raise WorkerError("UE_PS2_COMMAND must start with an existing .exe (no shell)")
        args[0] = str(program)
        game_args = argv_env("UE_GPU_ARGS", "[]")
        if any(a.lstrip("- /").casefold().startswith(("pixelstreamingurl", "pixelstreamingip",
                                                      "pixelstreamingport", "abslog")) for a in game_args):
            raise WorkerError("UE_GPU_ARGS must not override the streamer endpoint or log path")
        pattern = os.getenv("UE_PS2_READY_PATTERN")
        return cls(control.rstrip("/"), node, token, work, root, args, game_args, player, streamer,
                   ws_path("UE_PS2_PLAYER_PATH"), ws_path("UE_PS2_STREAMER_PATH"),
                   re.compile(pattern) if pattern else None)

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.token}", "X-Node-Id": self.node}

    @property
    def player_url(self):
        return f"ws://127.0.0.1:{self.player_port}{self.player_path}"


class ProcessTree:
    """Windows job with kill-on-close; attach suspended roots before they run."""

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcess", ctypes.c_longlong), ("PerJob", ctypes.c_longlong),
                    ("Flags", wintypes.DWORD), ("MinWS", ctypes.c_size_t),
                    ("MaxWS", ctypes.c_size_t), ("ActiveLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("Priority", wintypes.DWORD),
                    ("Scheduling", wintypes.DWORD)]

    class Accounting(ctypes.Structure):
        _fields_ = [("Times", ctypes.c_longlong * 4), ("Faults", wintypes.DWORD),
                    ("Total", wintypes.DWORD), ("Active", wintypes.DWORD),
                    ("Terminated", wintypes.DWORD)]

    def __init__(self):
        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("Basic", ProcessTree.BasicLimits), ("IO", ctypes.c_ulonglong * 6),
                        ("Memory", ctypes.c_size_t * 4)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        for name, result, args in (
            ("CreateJobObjectW", handle, (pointer, wintypes.LPCWSTR)),
            ("SetInformationJobObject", wintypes.BOOL, (handle, ctypes.c_int, pointer, dword)),
            ("QueryInformationJobObject", wintypes.BOOL, (handle, ctypes.c_int, pointer, dword, pointer)),
            ("AssignProcessToJobObject", wintypes.BOOL, (handle, handle)),
            ("TerminateJobObject", wintypes.BOOL, (handle, wintypes.UINT)),
            ("ResumeThread", dword, (handle,)),
            ("OpenProcess", handle, (dword, wintypes.BOOL, dword)),
            ("IsProcessInJob", wintypes.BOOL, (handle, handle, pointer)),
            ("CloseHandle", wintypes.BOOL, (handle,)),
        ):
            fn = getattr(kernel, name)
            fn.restype, fn.argtypes = result, args
        self.kernel = kernel
        self.handle = self.require(kernel.CreateJobObjectW(None, None))
        self.unverified = False
        limits = ExtendedLimits()
        limits.Basic.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway
        try:
            self.require(kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def require(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def start(self, args, cwd, log_path):
        import _winapi
        import msvcrt

        # Allowlist the Windows/session variables the packaged game and Node need.
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "TEMP", "TMP", "USERPROFILE",
                   "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                   "COMMONPROGRAMFILES", "PUBLIC", "HOMEDRIVE", "HOMEPATH", "COMPUTERNAME", "USERNAME"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        with log_path.open("ab", buffering=0) as log, open(os.devnull, "rb") as devnull:
            stdin, output = (msvcrt.get_osfhandle(f.fileno()) for f in (devnull, log))
            startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES,
                                             hStdInput=stdin, hStdOutput=output, hStdError=output,
                                             lpAttributeList={"handle_list": [stdin, output]})
            try:
                for handle in (stdin, output):
                    os.set_handle_inheritable(handle, True)
                proc, thread, _, _ = _winapi.CreateProcess(
                    args[0], subprocess.list2cmdline(args), None, None, True,
                    0x4 | subprocess.CREATE_NO_WINDOW | 0x80000, env, str(cwd), startup)
                try:
                    self.require(self.kernel.AssignProcessToJobObject(self.handle, proc))
                    if self.kernel.ResumeThread(thread) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                except BaseException:
                    # A failed assignment leaves a suspended, untracked process.
                    self.unverified = True
                    _winapi.TerminateProcess(proc, 1)
                    if _winapi.WaitForSingleObject(proc, 5000) == _winapi.WAIT_OBJECT_0:
                        self.unverified = False
                    raise
                finally:
                    _winapi.CloseHandle(thread)
                    _winapi.CloseHandle(proc)
            finally:
                for handle in (stdin, output):
                    os.set_handle_inheritable(handle, False)

    def active(self):
        info = self.Accounting()
        self.require(self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(info),
                                                           ctypes.sizeof(info), None))
        return info.Active

    def contains(self, pid):
        proc = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not proc:
            # Protected system listeners and PIDs that disappeared after enumeration
            # cannot establish ownership of either required signalling port.
            if ctypes.get_last_error() in (5, 87):
                return False
            self.require(proc)
        try:
            result = wintypes.BOOL()
            self.require(self.kernel.IsProcessInJob(proc, self.handle, ctypes.byref(result)))
            return bool(result.value)
        finally:
            self.kernel.CloseHandle(proc)

    def terminate(self):
        if self.active():
            self.require(self.kernel.TerminateJobObject(self.handle, 1))

    def close(self):
        self.kernel.CloseHandle(self.handle)


def tcp_listeners():
    """Yield (loopback, port, pid) for IPv4 and IPv6 TCP listeners."""
    from ipaddress import ip_address
    from socket import ntohs
    from struct import unpack_from

    get_table = ctypes.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
    get_table.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                          wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
    get_table.restype = wintypes.DWORD
    for family, stride, addr_offset, addr_size, port_offset, pid_offset in (
        (2, 24, 4, 4, 8, 20), (23, 56, 0, 16, 20, 52),
    ):
        size = wintypes.DWORD()
        buffer = None
        for _ in range(5):
            error = get_table(buffer, ctypes.byref(size), False, family, 3, 0)  # OWNER_PID_LISTENER
            if error == 122:  # table changed or the initial buffer was empty
                buffer = ctypes.create_string_buffer(size.value)
                continue
            if error == 50 and family == 23:  # IPv6 unavailable
                break
            if error:
                raise ctypes.WinError(error)
            count, = unpack_from("<I", buffer, 0)
            for i in range(count):
                row = 4 + i * stride
                address = ip_address(buffer[row + addr_offset:row + addr_offset + addr_size])
                port, = unpack_from("<I", buffer, row + port_offset)
                pid, = unpack_from("<I", buffer, row + pid_offset)
                yield address.is_loopback, ntohs(port & 0xFFFF), pid
            break
        else:
            raise WorkerError("Windows TCP listener table did not stabilize")


def validate_job(job):
    if (not isinstance(job, dict) or any(not isinstance(job.get(k), str) for k in
                                         ("id", "lease", "build_id", "entry", "sha256"))
            or not re.fullmatch(r"[0-9a-f]{32}", job["id"])
            or not job["lease"] or not job["build_id"]):
        raise WorkerError("invalid GPU claim payload")


def entry_file(root, entry):
    parts = entry.split("/")
    path = PureWindowsPath(entry)
    if (path.anchor or "\\" in entry or ":" in entry or path.suffix.lower() != ".exe"
            or any(not p or p in (".", "..") or p.endswith((" ", ".")) for p in parts)):
        raise WorkerError("artifact has an invalid executable entry")
    target = root.joinpath(*parts).resolve(strict=True)
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise WorkerError("artifact executable escapes its extraction root")
    return target


class Slot:
    def __init__(self, cfg, http, local, job):
        self.cfg, self.http, self.local = cfg, http, local
        self.id, self.lease = job["id"], job["lease"]
        self.job = job
        self.url = f"{cfg.control}/node/gpu/{self.id}"
        unique = f"{self.id}-{uuid.uuid4().hex}"
        self.work = cfg.work / "runs" / unique
        self.logs = cfg.work / "logs" / unique
        self.trees = []
        self.stop_extract = threading.Event()
        self.extract_task = None

    async def post(self, action, **extra):
        async with self.http.post(f"{self.url}/{action}", json={"lease": self.lease, **extra},
                                  allow_redirects=False) as response:
            if not 200 <= response.status < 300:
                raise HttpError(action, response.status)
            data = await response.json()
            if not isinstance(data, dict):
                raise WorkerError(f"invalid {action} reply")
            return data

    async def heartbeat(self):
        while True:
            try:
                status = (await self.post("heartbeat"))["status"]
            except HttpError as exc:
                # server.py currently returns 409 in cleanup, rather than a status body.
                if exc.status == 409:
                    return
                raise
            if status == "cleanup":
                return
            if status not in ("starting", "ready"):
                raise WorkerError("unexpected heartbeat state")
            await asyncio.sleep(HEARTBEAT_INTERVAL)

    async def download(self, archive):
        expected = self.job["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise WorkerError("invalid artifact SHA-256")
        digest = hashlib.sha256()
        timeout = aiohttp.ClientTimeout(total=None, connect=HTTP_TIMEOUT, sock_read=HTTP_TIMEOUT)
        async with self.http.get(f"{self.url}/artifact", params={"lease": self.lease},
                                 allow_redirects=False, timeout=timeout) as response:
            if response.status != 200:
                raise HttpError("artifact", response.status)
            size = 0
            with archive.open("xb") as output:
                async for part in response.content.iter_chunked(MIB):
                    size += len(part)
                    if size > 32 * 1024 * MIB:
                        raise WorkerError("artifact exceeds 32 GiB")
                    digest.update(part)
                    output.write(part)
                    await asyncio.sleep(0)  # give the watchdog a turn on buffered reads
        if not size or digest.hexdigest() != expected:
            raise WorkerError("artifact SHA-256 does not match")

    def start_tree(self, argv, cwd, name):
        tree = ProcessTree()
        self.trees.append(tree)
        tree.start(argv, cwd, self.logs / name)
        return tree

    def signal_ports(self, signal):
        ports = {self.cfg.player_port, self.cfg.streamer_port}
        found = set()
        for loopback, port, pid in tcp_listeners():
            if port in ports:
                if not loopback or not signal.contains(pid):
                    raise WorkerError("configured PS2 port is non-loopback or owned by another process")
                found.add(port)
            elif not loopback and signal.contains(pid):
                raise WorkerError("signalling process has a non-loopback TCP listener")
        return found == ports

    async def start(self):
        self.work.mkdir(parents=True)
        self.logs.mkdir(parents=True)
        archive, dest = self.work / "artifact.zip", self.work / "game"
        await self.download(archive)

        def check():
            if self.stop_extract.is_set():
                raise WorkerError("artifact extraction stopped")

        self.extract_task = asyncio.create_task(asyncio.to_thread(extract_zip, archive, dest, check=check))
        await asyncio.shield(self.extract_task)
        archive.unlink()
        exe = entry_file(dest, self.job["entry"])
        signal = self.start_tree(self.cfg.signal_argv, self.cfg.root, "signalling.log")
        while not self.signal_ports(signal):
            if not signal.active():
                raise WorkerError("signalling process exited during startup")
            await asyncio.sleep(0.5)
        # Confirm both ports accept IPv4 loopback; don't create a player WS before play.
        for port in (self.cfg.player_port, self.cfg.streamer_port):
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), HTTP_TIMEOUT)
            writer.close()
            await writer.wait_closed()
        ue = self.start_tree([str(exe), "-RenderOffscreen", "-Unattended", "-StdOut", "-FullStdOutLogOutput",
                              f"-abslog={self.logs / 'ue-engine.log'}",
                              f"-PixelStreamingURL=ws://127.0.0.1:{self.cfg.streamer_port}{self.cfg.streamer_path}",
                              *self.cfg.game_args], exe.parent, "ue-stdio.log")
        # A packaged bootstrap can exit after creating the real UE child. Check the job, not its PID.
        await asyncio.sleep(2)
        if self.cfg.ready_pattern:
            with (self.logs / "signalling.log").open("rb") as stream:
                pending = b""
                while True:
                    if not signal.active() or not ue.active():
                        raise WorkerError("PS2 or UE exited before streamer registration")
                    chunk = stream.read(64 * 1024)
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()[-64 * 1024:]
                    if any(self.cfg.ready_pattern.search(line.decode("utf-8", "replace")) for line in lines):
                        break
                    await asyncio.sleep(0 if chunk else 0.5)
        if not signal.active() or not ue.active() or not self.signal_ports(signal):
            raise WorkerError("PS2 or UE is not alive at readiness")
        return signal, ue

    async def monitor(self, signal, ue):
        while True:
            if not signal.active() or not ue.active() or not self.signal_ports(signal):
                raise WorkerError("PS2/UE process or listener disappeared")
            await asyncio.sleep(2)

    async def tunnel_once(self, first_open):
        timeout = aiohttp.ClientWSTimeout(ws_close=3)
        async with self.http.ws_connect(f"{self.url}/tunnel", params={"lease": self.lease},
                                        timeout=timeout, heartbeat=15, max_msg_size=MIB) as remote:
            first_open.set()
            first = await remote.receive()  # waiting for a browser is not a receive timeout
            if first.type != aiohttp.WSMsgType.TEXT:
                if remote.exception():
                    raise remote.exception()
                if first.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    return
                raise WorkerError("tunnel play frame must be text")
            try:
                play = json.loads(first.data)
            except ValueError:
                raise WorkerError("invalid tunnel play JSON") from None
            if (not isinstance(play, dict) or play.get("play") is not True
                    or not isinstance(play.get("iceServers"), list)
                    or any(not isinstance(x, dict) for x in play["iceServers"])):
                raise WorkerError("invalid tunnel play envelope")
            async with self.local.ws_connect(self.cfg.player_url, timeout=timeout,
                                             max_msg_size=MIB) as local:
                await race(self.forward(remote, local), self.forward(local, remote, play["iceServers"]))

    @staticmethod
    async def forward(source, dest, ice_servers=None):
        async for msg in source:
            if msg.type == aiohttp.WSMsgType.ERROR:
                raise source.exception() or WorkerError("WebSocket transport failed")
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise WorkerError("PS2 signalling supports text frames only")
            text = msg.data
            if ice_servers:
                packet = json.loads(text)
                if isinstance(packet, dict) and packet.get("type") == "config":
                    options = packet.get("peerConnectionOptions")
                    options = options if isinstance(options, dict) else {}
                    options["iceServers"] = ice_servers
                    packet["peerConnectionOptions"] = options
                    text = json.dumps(packet, separators=(",", ":"))
            await asyncio.wait_for(dest.send_str(text), HTTP_TIMEOUT)
        if source.exception():
            raise source.exception()

    async def tunnels(self, first_open):
        while True:
            try:
                await self.tunnel_once(first_open)
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status != 409 or not first_open.is_set():
                    raise HttpError("tunnel", exc.status) from None
                # The previous slot may still be in server.py's finally block.
            await asyncio.sleep(0.5)

    async def serve(self):
        first_open = asyncio.Event()

        # The startup timeout must not limit a healthy ready session.
        async def lifecycle():
            async with asyncio.timeout(START_TIMEOUT):
                signal, ue = await self.start()
            await race(self.tunnels(first_open), self.ready_and_monitor(first_open, signal, ue))

        await race(self.heartbeat(), lifecycle())

    async def ready_and_monitor(self, first_open, signal, ue):
        await asyncio.wait_for(first_open.wait(), HTTP_TIMEOUT)
        if not signal.active() or not ue.active():
            raise WorkerError("PS2 or UE exited before ready announcement")
        if (await self.post("ready")).get("status") != "ready":
            raise WorkerError("control plane did not acknowledge ready")
        LOG.info("GPU session %s ready; logs: %s", self.id, self.logs)
        await self.monitor(signal, ue)

    async def cleanup(self):
        self.stop_extract.set()
        try:
            for tree in self.trees:
                tree.terminate()
            async with asyncio.timeout(15):
                while any(tree.active() for tree in self.trees):
                    await asyncio.sleep(0.1)
                if any(tree.unverified for tree in self.trees):
                    raise WorkerError("a process could not be confirmed terminated")
                if self.extract_task is not None:
                    await asyncio.wait({self.extract_task})
                    if not self.extract_task.cancelled():
                        self.extract_task.exception()
            if self.work.exists():
                await asyncio.to_thread(shutil.rmtree, self.work)
        finally:
            for tree in self.trees:
                tree.close()  # kill-on-close fallback even if verification fails

    async def confirm_clean(self, ok):
        # For local failures, server.py only permits /clean after expiry moves the
        # session to cleanup. Never heartbeat here (it would extend that deadline).
        async with asyncio.timeout(75):
            while True:
                try:
                    result = await self.post("clean", ok=ok)
                    if result.get("ok") is True and result.get("status") == ("ended" if ok else "cleanup"):
                        return
                    raise WorkerError("unexpected clean acknowledgement")
                except HttpError as exc:
                    if exc.status != 409 and exc.status < 500:
                        raise
                except (aiohttp.ClientError, TimeoutError):
                    pass
                await asyncio.sleep(2)


async def race(*operations):
    tasks = [asyncio.create_task(op) for op in operations]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def reject_redirect(*_):
    # ws_connect follows redirects internally; never let a redirect forward bearer or lease.
    raise WorkerError("redirect refused")


async def run(cfg, marker):
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT, connect=HTTP_TIMEOUT, sock_read=HTTP_TIMEOUT)
    async with (aiohttp.ClientSession(headers=cfg.headers, timeout=timeout, trace_configs=[trace],
                                      cookie_jar=aiohttp.DummyCookieJar()) as http,
                aiohttp.ClientSession(timeout=timeout, trace_configs=[trace],
                                      cookie_jar=aiohttp.DummyCookieJar()) as local):
        while True:
            try:
                async with http.post(f"{cfg.control}/node/gpu/claim", json={}, allow_redirects=False) as response:
                    if response.status != 200:
                        raise HttpError("claim", response.status)
                    job = (await response.json())["job"]
            except (aiohttp.ClientError, TimeoutError) as exc:
                LOG.warning("claim unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(3)
                continue
            if job is None:
                await asyncio.sleep(2)
                continue
            validate_job(job)
            slot = Slot(cfg, http, local, job)
            # A stale or partially written marker quarantines the slot; no lease or
            # credentials are written to disk and restart never invents a clean ack.
            with marker.open("x", encoding="ascii") as file:
                file.write(slot.id + "\n")
                file.flush()
                os.fsync(file.fileno())
            LOG.info("claimed GPU session %s", slot.id)
            try:
                await slot.serve()
            except Exception as exc:
                log_error("session stopped", exc)
            finally:
                try:
                    await slot.cleanup()
                except Exception as exc:
                    log_error("local cleanup not verified; node quarantined", exc)
                    await slot.confirm_clean(False)
                    raise WorkerError("local cleanup was not verified") from None
            # Cancellation/abnormal exit leaves the marker in place.
            await slot.confirm_clean(True)
            marker.unlink()
            LOG.info("GPU session %s cleaned and acknowledged", slot.id)


def log_error(message, exc):
    # aiohttp exception strings can contain URLs with the lease; never log them.
    if isinstance(exc, WorkerError):
        LOG.error("%s: %s", message, exc)
    else:
        LOG.error("%s: %s (errno=%s, winerror=%s)", message, type(exc).__name__,
                  getattr(exc, "errno", None), getattr(exc, "winerror", None))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if os.name != "nt":
            raise WorkerError("GPU worker requires Windows")
        import msvcrt

        cfg = Config.load()
        cfg.work.mkdir(parents=True, exist_ok=True)
        marker = cfg.work / "active-session"
        with (cfg.work / "worker.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise WorkerError("GPU work directory is already locked") from None
            if marker.exists():
                raise WorkerError("stale active-session marker: verify local cleanup and reconcile control plane before reuse")
            asyncio.run(run(cfg, marker))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        log_error("GPU worker stopped", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
