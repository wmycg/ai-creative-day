"""Build one Unity Web job inside the disposable Windows guest."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import stat
import subprocess
import time
import zipfile
from pathlib import Path


class JobError(Exception):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


STARTUP_ERRORS = (
    ("license", re.compile(r"no valid (?:unity )?licen[cs]e|no (?:unity )?licen[cs]e (?:found|available)|"
                           r"(?:failed|unable) to (?:activate|acquire|update).*licen[cs]e|"
                           r"licen[cs]e (?:is not active|has expired)|"
                           r"licensingclient.*(?:failed|timed out)", re.I)),
    ("worker", re.compile(r"webgl.*(?:not installed|module .*missing)|"
                           r"(?:build target|platform).*webgl.*not supported", re.I)),
    ("packages", re.compile(r"an error occurred while resolving packages|error resolving packages|"
                             r"project has invalid dependencies|cannot (?:find|resolve) package|"
                             r"(?:failed|unable) to (?:resolve|add|download) package|"
                             r"(?:invalid|failed to (?:parse|read)).*manifest\.json", re.I)),
    ("import", re.compile(r"error CS\d{4}\b|scripts have compiler errors|"
                            r"compilation (?:failed|errors)|asset import failed|"
                            r"(?:failed|unable) to import (?:asset|project)|"
                            r"executeMethod.*(?:not found|could not be found)", re.I)),
)


def _inject(project: Path, portal: Path) -> None:
    name = "UnityPortalGuestEditor_C5D0BD0A"
    editor_dir = project / "Assets" / "Editor" / name
    template_dir = project / "Assets" / "WebGLTemplates" / "UnityPortal"
    for directory in (editor_dir, template_dir):
        if directory.with_suffix(".meta").exists():
            raise JobError("import", f"Project contains a reserved asset: {directory.name}.meta")
        try:
            directory.mkdir(parents=True)
        except FileExistsError as exc:
            raise JobError("import", f"Project contains a reserved asset: {directory.name}") from exc
    (editor_dir / (name + ".asmdef")).write_text(
        json.dumps({"name": name, "includePlatforms": ["Editor"], "autoReferenced": False}),
        encoding="utf-8",
    )
    shutil.copyfile(portal / "unity_build.cs", editor_dir / "UnityPortalBuild.cs")
    shutil.copyfile(portal / "web_template.html", template_dir / "index.html")


def _status(path: Path) -> tuple[str, str]:
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines() if path.is_file() else []
    if lines and lines[0] in {"worker", "import", "scenes", "build", "complete"}:
        return lines[0], "\n".join(lines[1:])
    return "", ""


def _startup_error(log: Path) -> tuple[str, str]:
    matches = {}
    with log.open(encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            for stage, pattern in STARTUP_ERRORS:
                if stage not in matches and pattern.search(line):
                    matches[stage] = line.strip()[:1500]
    for stage, _ in STARTUP_ERRORS:
        if stage in matches:
            return stage, matches[stage]
    return "import", "Unity did not reach the build entry point. See editor.log."


def _run_editor(command: list[str], job: Path, timeout: float) -> int:
    with subprocess.Popen(command, cwd=job, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                process.kill()
            raise


def _plain_mode(path: Path) -> int:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise JobError("artifact", f"Link or reparse point in Web output: {path.name}")
    return info.st_mode


def _package(output: Path, job: Path) -> None:
    if not stat.S_ISDIR(_plain_mode(output)):
        raise JobError("artifact", "Web output directory is missing.")
    pending = [output]
    index = False
    temporary = job / "build.zip.part"
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED) as bundle:
            while pending:
                for item in sorted(pending.pop().iterdir()):
                    mode = _plain_mode(item)
                    if stat.S_ISDIR(mode):
                        pending.append(item)
                    elif stat.S_ISREG(mode):
                        name = item.relative_to(output).as_posix()
                        bundle.write(item, name)
                        index |= name == "index.html"
                    else:
                        raise JobError("artifact", f"Unsupported output entry: {item.name}")
        if not index:
            raise JobError("artifact", "Web output is missing index.html.")
        temporary.replace(job / "build.zip")
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--editor-root", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--timeout", required=True, type=int)
    args = parser.parse_args()
    deadline = time.monotonic() + args.timeout
    job = args.work.resolve(strict=True)
    portal = job / "unity_portal"
    project = job / "project"
    source = job / "source.zip"
    output = job / "web-build"
    editor_log = job / "editor.log"
    stage_file = job / "stage.txt"
    stage = "worker"
    error = None

    with (job / "guest.log").open("w", encoding="utf-8") as log:
        try:
            from .archive import ArchiveError, extract_project, inspect_project

            if args.timeout <= 0:
                raise JobError("worker", "Build timeout must be positive.")
            stage = "version"
            if not re.fullmatch(r"6000\.3\.\d+f\d+", args.version):
                raise JobError(stage, f"Expected a Unity 6.3 LTS version, got {args.version!r}.")
            stage = "archive"
            try:
                info = inspect_project(source)
                if info.version != args.version:
                    raise JobError("version", f"Project requires {info.version}, not {args.version}.")
                print(f"Project root: {'/'.join(info.root) or '/'}; version: {info.version}", file=log)
            except ArchiveError as exc:
                raise JobError(exc.stage, str(exc)) from exc

            stage = "worker"
            editor = args.editor_root.resolve() / args.version / "Editor" / "Unity.exe"
            if not editor.is_file():
                raise JobError("version", f"Unity Editor is not installed: {editor}")
            module = editor.parent / "Data" / "PlaybackEngines" / "WebGLSupport"
            if not module.is_dir():
                raise JobError("worker", f"Unity Web Build Support module is not installed: {module}")
            for name in ("unity_build.cs", "web_template.html"):
                if not (portal / name).is_file():
                    raise JobError("worker", f"Missing guest dependency: {name}.")
            for path in (project, output, stage_file, job / "build.zip", job / "build.zip.part"):
                if path.exists() or path.is_symlink():
                    raise JobError("worker", f"Expected a fresh job; already exists: {path.name}.")

            stage = "archive"
            try:
                extract_project(source, project)
            except ArchiveError as exc:
                raise JobError(exc.stage, str(exc)) from exc
            stage = "import"
            _inject(project, portal)
            editor_log.touch()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise JobError(stage, "Build timeout elapsed before Unity started.")

            command = [str(editor), "-batchmode", "-nographics", "-quit", "-buildTarget", "WebGL",
                       "-projectPath", str(project), "-executeMethod", "UnityPortalGuest.C5D0BD0A.Build.Run",
                       "-logFile", str(editor_log), "-unityPortalOutput", str(output),
                       "-unityPortalStage", str(stage_file)]
            print(f"Starting Unity; timeout remaining: {remaining:.1f} s", file=log, flush=True)
            stage = "worker"
            try:
                returncode = _run_editor(command, job, remaining)
            except subprocess.TimeoutExpired as exc:
                phase, _ = _status(stage_file)
                raise JobError("build" if phase == "complete" else phase or "import",
                               f"Unity timed out after the configured {args.timeout} seconds. See editor.log.") from exc

            phase, detail = _status(stage_file)
            print(f"Unity returned {returncode}; last phase: {phase or 'startup'}", file=log)
            if returncode or phase != "complete":
                if not phase:
                    phase, detail = _startup_error(editor_log)
                if phase == "complete":
                    phase = "build"
                raise JobError(phase, detail or f"Unity did not complete the Web build (exit {returncode}). See editor.log.")
            stage = "artifact"
            _package(output, job)
            stage = "complete"
        except Exception as exc:
            if isinstance(exc, JobError):
                stage = exc.stage
            error = str(exc)[:4000] or type(exc).__name__
            print(f"{stage}: {error}", file=log)
        finally:
            editor_log.touch(exist_ok=True)
            result = {"ok": error is None, "stage": stage, "error": error}
            temporary = job / "result.json.part"
            temporary.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
            temporary.replace(job / "result.json")
    return int(error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
