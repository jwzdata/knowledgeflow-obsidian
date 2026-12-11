"""Record knowledge-inflow starts independently of the pipeline's reports."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

TRIGGER_ENV = "KNOWLEDGEFLOW_TRIGGER"
TRIGGERS = {"obsidian-manual", "obsidian-scheduled", "scheduled", "external"}


def _process_details(pid: int) -> tuple[int, str | None]:
    if os.name != "posix":
        return 0, None
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
            check=True, capture_output=True, encoding="utf-8", errors="replace", timeout=0.5,
        )
        parent_pid, executable = result.stdout.strip().split(maxsplit=1)
        return int(parent_pid), Path(executable).name[:160] or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0, None


def _caller_chain(parent_pid: int) -> list[dict]:
    callers = []
    pid = parent_pid
    for _ in range(4):
        if pid <= 0:
            break
        next_pid, name = _process_details(pid)
        callers.append({"pid": pid, "process": name})
        if next_pid == pid:
            break
        pid = next_pid
    return callers


def record_trigger(path: Path, command: str, *, offline: bool = False, dry_run: bool = False) -> None:
    """Append a start record before pipeline work, when the existing lock is held."""
    started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    trigger = os.environ.get(TRIGGER_ENV, "external")
    parent_pid = os.getppid()
    record = {
        "started_at": started_at,
        "command": command,
        "trigger": trigger if trigger in TRIGGERS else "external",
        "pid": os.getpid(),
        "process": Path(sys.executable).name,
        "parent_pid": parent_pid,
        "callers": _caller_chain(parent_pid),
        "offline": offline,
        "dry_run": dry_run,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        print(f"Knowledge inflow trigger log could not be written: {error}", file=sys.stderr)
