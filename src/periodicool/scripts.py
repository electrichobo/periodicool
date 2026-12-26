"""Custom scripts: Sonarr's Custom Script connection. A program the user picked under
Settings, Connect runs on the events they chose, with the details in its environment.

Release names come from strangers, so nothing here goes through a shell or an
argument: values travel only as environment variables. The script gets a small,
clean environment (never PeriodiCool's own keys), and it may not live in the
library, downloads or import folders, so a downloaded file can never be run.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from periodicool.config import Settings

DEFAULT_TIMEOUT_S = 300
MAX_TIMEOUT_S = 3600
OUTPUT_LIMIT = 8 * 1024
KILL_GRACE_S = 2.0
# Passed on from PeriodiCool's own environment; everything else is left out.
KEEP_ENV = {"PATH", "HOME", "LANG", "TZ", "TMPDIR"}
if os.name == "nt":
    KEEP_ENV |= {"SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE"}

_running: set[subprocess.Popen] = set()
_running_lock = threading.Lock()


@dataclass(frozen=True)
class Result:
    ok: bool
    what: str  # one line: what happened
    output: str = ""  # the end of what the script printed


def check_path(raw: str, settings: Settings) -> str | None:
    """Why this path may not be run, or None when it may."""
    if not raw:
        return "Enter the path of the script."
    path = Path(raw)
    if not path.is_absolute():
        return "Use a full path, as PeriodiCool sees it, such as /config/scripts/on-import.sh."
    try:
        real = path.resolve(strict=True)
    except OSError, RuntimeError, ValueError:
        return f"{raw} does not exist (as PeriodiCool sees it)."
    if not real.is_file():
        return f"{raw} is not a file."
    for name, folder in (
        ("library", settings.library_dir),
        ("downloads", settings.downloads_dir),
        ("import", settings.import_dir),
    ):
        if folder is not None and real.is_relative_to(folder.resolve()):
            return (
                f"The script is inside the {name} folder. Keep scripts apart from downloaded "
                "files, for example in /config/scripts."
            )
    if not os.access(real, os.X_OK):
        return f"PeriodiCool may not run {raw}. Make it executable (chmod +x)."
    return None


def variables(payload: Mapping, library_dir: Path) -> dict[str, str]:
    """A webhook payload as the script's variables, plus the file's full path."""
    magazine = payload.get("magazine") or {}
    issue = payload.get("issue") or {}
    release = payload.get("release") or {}
    file = payload.get("file") or {}
    health = payload.get("health") or {}
    path = Path(library_dir).absolute() / file["path"] if file.get("path") else None
    values = {
        "eventtype": payload.get("eventType"),
        "instancename": payload.get("instanceName"),
        "applicationurl": payload.get("applicationUrl"),
        "magazine_id": magazine.get("id"),
        "magazine_title": magazine.get("title"),
        "magazine_issn": magazine.get("issn"),
        "magazine_frequency": magazine.get("frequency"),
        "issue_key": issue.get("key"),
        "issue_date": issue.get("coverDate"),
        "issue_number": issue.get("issueNumber"),
        "issue_volume": issue.get("volumeNumber"),
        "issue_special": issue.get("special"),
        "issuefile_path": path,
        "issuefile_relativepath": file.get("path"),
        "issuefile_format": file.get("format"),
        "issuefile_size": file.get("size"),
        "issuefile_hardlinked": _hardlinked(path) if path else None,
        "release_title": release.get("title"),
        "release_indexer": release.get("indexer"),
        "release_size": release.get("size"),
        "release_protocol": release.get("protocol"),
        "download_client": release.get("downloadClient"),
        "download_id": release.get("downloadId"),
        "reason": payload.get("reason"),
        "health_issue_name": health.get("name"),
        "health_issue_level": health.get("level"),
        "health_issue_message": health.get("message"),
    }
    return {f"periodicool_{name}": _text(value) for name, value in values.items()}


def _hardlinked(path: Path) -> bool:
    try:
        return path.stat().st_nlink > 1
    except OSError:
        return False


def _text(value) -> str:
    if value is None:
        return ""
    return "".join(" " if c in "\0\r\n" else c for c in str(value))


def environment(own: Mapping[str, str], base: Mapping[str, str] | None = None) -> dict[str, str]:
    base = os.environ if base is None else base
    kept = {k: v for k, v in base.items() if k.upper() in KEEP_ENV or k.startswith("LC_")}
    return kept | dict(own)


def run(raw: str, own: Mapping[str, str], settings: Settings, timeout: float) -> Result:
    """Run the script and wait for it. Its whole process group is stopped at `timeout`."""
    if problem := check_path(raw, settings):
        return Result(False, problem)
    path = Path(raw)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            [str(path)],
            env=environment(own),
            cwd=path.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return Result(
            False,
            f"could not start: {exc.strerror or exc}. Its first line must name an installed "
            "program, such as #!/bin/sh, with Unix line endings.",
        )
    with _running_lock:
        _running.add(proc)
    tail = bytearray()
    reader = threading.Thread(target=_read, args=(proc.stdout, tail), daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _stop(proc)
    finally:
        with _running_lock:
            _running.discard(proc)
    # A child the script left behind can hold the pipe open; do not wait for it.
    reader.join(1.0)
    output = bytes(tail).decode("utf-8", "replace").strip()
    if timed_out:
        return Result(False, f"stopped after {timeout:g} seconds (its time limit)", output)
    if proc.returncode != 0:
        last = output.splitlines()[-1].strip()[:200] if output else ""
        what = f"exit code {proc.returncode}"
        return Result(False, f"{what}: {last}" if last else what, output)
    return Result(True, f"finished in {time.monotonic() - started:.1f} s", output)


def _read(pipe, tail: bytearray) -> None:
    """Keep the end of the output, and keep reading so the script never blocks."""
    with pipe:
        while chunk := pipe.read1(4096):
            tail += chunk
            del tail[:-OUTPUT_LIMIT]


def _stop(proc: subprocess.Popen) -> None:
    """End the script and everything it started."""
    if os.name == "nt":  # development only
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            try:
                proc.wait(KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                continue
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(KILL_GRACE_S)


def stop_running() -> None:
    """Stop every script that is running (PeriodiCool is shutting down)."""
    with _running_lock:
        procs = list(_running)
    for proc in procs:
        _stop(proc)
