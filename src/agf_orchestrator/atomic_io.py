"""Atomic, flock-synchronized JSON persistence with .bak recovery for AGF."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock on `<path>.lock`."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _read_json(path: Path, default: Any) -> Any:
    for candidate in (path, path.with_name(path.name + ".bak")):
        try:
            return json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return default


def atomic_read_json(path: Path, default: Any = None) -> Any:
    """Read JSON safely under flock, with backup recovery."""
    with file_lock(path):
        return _read_json(path, default)


def _replace_text(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_json(path: Path, data: Any, indent: int) -> None:
    payload = json.dumps(data, indent=indent, ensure_ascii=False)
    if path.is_file():
        try:
            previous = path.read_text(encoding="utf-8")
            json.loads(previous)
        except (OSError, ValueError):
            pass
        else:
            _replace_text(path.with_name(path.name + ".bak"), previous)
    _replace_text(path, payload)


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """Atomically write JSON with a private backup and mutual exclusion."""
    with file_lock(path):
        _write_json(path, data, indent)


def atomic_update_json(path: Path, update: Callable[[Any], Any], *, default: Any) -> Any:
    """Apply a read-modify-write under a single interprocess lock."""
    with file_lock(path):
        result = update(_read_json(path, default))
        _write_json(path, result, 2)
        return result
