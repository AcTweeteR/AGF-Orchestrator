"""Portable configuration, path resolution, and rotating logger helpers for AGF."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def default_state_dir() -> Path:
    """Return the canonical AGF state directory without hardcoded user paths."""
    return Path(os.environ.get("AGF_STATE_DIR", "~/.agf-orchestrator")).expanduser().resolve()


def default_projects_root() -> Path:
    """Return the user's AI-Projects root directory portably."""
    return (
        Path(os.environ.get("AGF_PROJECTS_ROOT", str(Path.home() / "Documents" / "AI-Projects")))
        .expanduser()
        .resolve()
    )


def configure_rotating_logger(
    name: str,
    log_path: Path,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 3,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure a logger with size-bounded rotation to prevent runaway log growth."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(level)
    resolved = str(log_path.resolve())
    for existing in logger.handlers:
        if (
            isinstance(existing, RotatingFileHandler)
            and getattr(existing, "baseFilename", None) == resolved
        ):
            return logger
    handler = RotatingFileHandler(
        resolved,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)
    return logger
