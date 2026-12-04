"""Verified process identity, start-time token capture, and safe termination."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from typing import Any


def capture_process_token(pid: int) -> tuple[int, str]:
    """Return `(uid, lstart_token)` for `pid`, or raise RuntimeError if not running."""
    proc = subprocess.run(
        ["ps", "-p", str(int(pid)), "-o", "uid=,lstart="],
        capture_output=True,
        text=True,
        timeout=5.0,
        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"process {pid} not found")
    line = proc.stdout.strip().splitlines()[0].strip()
    parts = line.split(None, 1)
    if len(parts) != 2:
        raise RuntimeError(f"unexpected ps output for pid {pid}: {line!r}")
    return int(parts[0]), " ".join(parts[1].split())


def _inspect_pid(pid: int) -> tuple[int, str, str] | None:
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    proc = subprocess.run(
        ["ps", "-ww", "-p", str(int(pid)), "-o", "uid=,lstart=,command="],
        capture_output=True,
        text=True,
        timeout=5.0,
        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    line = proc.stdout.strip().splitlines()[0].strip()
    # uid + 5-token lstart (e.g. "Sat Nov 28 09:15:00 2026") + command
    tokens = line.split(None, 6)
    if len(tokens) < 7:
        return None
    uid = int(tokens[0])
    lstart = " ".join(tokens[1:6])
    cmd = tokens[6]
    return uid, lstart, cmd


def is_verified_worker_alive(worker_row: dict[str, Any]) -> bool:
    """Verify PID is alive, owned by current user, and matches token and mission_id."""
    try:
        pid = int(worker_row.get("pid") or 0)
        expected_uid = int(
            worker_row.get("uid") if worker_row.get("uid") is not None else os.getuid()
        )
    except (TypeError, ValueError):
        return False
    token = str(worker_row.get("process_start_token") or "").strip()
    mission_id = str(worker_row.get("mission_id") or "").strip()
    if pid <= 1 or not token or not mission_id:
        return False
    info = _inspect_pid(pid)
    if info is None:
        return False
    uid, lstart, cmd = info
    if uid != expected_uid or uid != os.getuid():
        return False
    if lstart != token:
        return False
    return bool(
        re.search(r"(?:^|\s)-m\s+agf_desktop\.bg_worker(?:\s|$)", cmd)
        and re.search(rf"(?:^|\s)--mission-id\s+{re.escape(mission_id)}(?:\s|$)", cmd)
    )


def terminate_verified_worker(
    store: Any,
    mission_id: str,
    reason: str = "terminated",
    *,
    worker_id: str | None = None,
    observed_heartbeat: str | None = None,
) -> list[int]:
    """Terminate ONLY verified live workers belonging to `mission_id`."""
    from .mission_store import ACTIVE_WORKER_STATUSES

    terminated: list[int] = []
    workers = store.list_workers(mission_id)
    for w in workers:
        if worker_id is not None and w["worker_id"] != worker_id:
            continue
        if observed_heartbeat is not None and w["heartbeat_at"] != observed_heartbeat:
            continue
        if w.get("status") not in ACTIVE_WORKER_STATUSES:
            continue
        if not is_verified_worker_alive(w):
            store.finish_worker(
                w["worker_id"], status="LOST", last_error=f"stale or unverified pid ({reason})"
            )
            continue
        pid = int(w["pid"])
        for fn in (lambda p: os.killpg(p, signal.SIGTERM), lambda p: os.kill(p, signal.SIGTERM)):
            try:
                fn(pid)
            except OSError:
                pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and is_verified_worker_alive(w):
            time.sleep(0.05)
        if is_verified_worker_alive(w):
            for fn in (
                lambda p: os.killpg(p, signal.SIGKILL),
                lambda p: os.kill(p, signal.SIGKILL),
            ):
                try:
                    fn(pid)
                except OSError:
                    pass
        store.finish_worker(w["worker_id"], status="TERMINATED", last_error=reason)
        terminated.append(pid)
    return terminated
