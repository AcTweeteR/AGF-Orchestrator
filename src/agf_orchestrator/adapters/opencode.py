"""OpenCode (anomalyco/opencode) Execution Harness adapter for AGF.

Supports local Ollama models and authorized subscription providers under AGF's
fail-closed 0-EUR policy and shared quota-group tracking.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..recovery import classify_error
from ..security_guard import (
    SecurityViolationError,
    build_sanitized_env,
    run_sandboxed_subprocess,
)
from .codex import CodexAdapter, CodexProcessResult


def resolve_opencode_executable(explicit: str | None = None) -> str | None:
    if explicit:
        path = Path(explicit).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which("opencode")


def build_opencode_ollama_config(
    *,
    base_url: str = "http://127.0.0.1:11434/v1",
    models: tuple[str, ...] = ("qwen3.5:9b-q4_K_M", "qwen3:14b", "deepseek-coder-v2:16b"),
    major: int = 1,
) -> dict[str, Any]:
    """Configure an isolated local Ollama client for the detected OpenCode major."""
    if major == 2:
        return {"providers": {"ollama": {"settings": {"baseURL": base_url}}}}
    return {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "ollama": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": base_url},
                "models": {m: {} for m in models},
            }
        },
    }


@dataclass(frozen=True)
class OpenCodeSessionState:
    session_id: str | None
    provider: str
    model: str
    quota_group: str
    exit_code: int
    error_category: str | None = None
    retry_after_seconds: float | None = None


class OpenCodeAdapter(CodexAdapter):
    """Alternative Execution Harness using OpenCode CLI (never replaces Codex)."""

    name = "opencode"

    def __init__(
        self,
        *,
        executable: str | None = None,
        model: str = "ollama/qwen3:14b",
        quota_group: str = "local_ollama",
        timeout: float = 300.0,
        extra_denied_paths: tuple[Path, ...] = (),
    ):
        super().__init__(executable=executable, timeout=timeout)
        self.model = model
        self.quota_group = quota_group
        self.extra_denied_paths = extra_denied_paths
        self.last_session: OpenCodeSessionState | None = None
        self._local_config: tempfile.TemporaryDirectory | None = None

    def is_available(self) -> bool:
        return resolve_opencode_executable(self.executable) is not None

    def execute(
        self,
        instruction: str,
        repository: str,
        *,
        sandbox: str = "workspace-write",
        output_schema=None,
        resume_session_id: str | None = None,
    ) -> CodexProcessResult:
        exe = resolve_opencode_executable(self.executable)
        if not exe:
            self.last_session = OpenCodeSessionState(
                session_id=resume_session_id,
                provider="opencode",
                model=self.model,
                quota_group=self.quota_group,
                exit_code=127,
                error_category="model_unavailable",
            )
            return CodexProcessResult(
                "",
                127,
                "",
                "opencode CLI is not installed",
                transport_error="opencode CLI is not installed",
            )

        local = self.model.startswith("ollama/")
        probe_env = build_sanitized_env()
        probe_writes: list[Path] = []
        worktree = Path(repository).resolve()
        if local:
            if self._local_config is None:
                self._local_config = tempfile.TemporaryDirectory(prefix="agf-opencode-", dir="/tmp")
            probe_env["XDG_DATA_HOME"] = str(Path(self._local_config.name) / "data")
            probe_writes.append(Path(self._local_config.name))
        else:
            probe_writes.append(Path.home() / ".local" / "share" / "opencode")
        try:
            version = run_sandboxed_subprocess(
                [exe, "--version"],
                cwd=worktree,
                env=probe_env,
                timeout=8,
                allowed_write_dirs=probe_writes,
                extra_denied_paths=self.extra_denied_paths,
                loopback_only=local,
            )
            match = (
                re.fullmatch(
                    r"(?:opencode\s+)?v?([12])\.\d+\.\d+(?:[-+][\w.-]+)?",
                    version.stdout.strip(),
                    re.I,
                )
                if version.returncode == 0
                else None
            )
        except (OSError, SecurityViolationError, subprocess.SubprocessError):
            match = None
        if match is None:
            message = "unsupported or undetectable OpenCode CLI version"
            self.last_session = OpenCodeSessionState(
                None, "opencode", self.model, self.quota_group, 126, "model_unavailable"
            )
            return CodexProcessResult("", 126, "", message, transport_error=message)
        major = int(match.group(1))
        cmd = [exe, "run", "--auto", "--model", self.model, "--format", "json"]
        if major == 2:
            cmd.append("--standalone")
        elif local:
            cmd.append("--pure")
        if resume_session_id:
            cmd.extend(["--session", resume_session_id])
        cmd.append(instruction)

        home = Path.home()
        if self._local_config is None:
            self._local_config = tempfile.TemporaryDirectory(
                prefix="agf-opencode-", dir="/private/tmp"
            )
        isolated = Path(self._local_config.name).resolve()
        allowed_dirs = [
            home / ".local" / "share" / "opencode",
            home / ".local" / "state" / "opencode",
            home / ".cache" / "opencode",
            isolated,
        ]
        safe_env = build_sanitized_env(
            {
                k: os.environ[k]
                for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")
                if k in os.environ
            }
        )
        safe_env["TMPDIR"] = str(isolated)
        if local:
            for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
                directory = isolated / kind.lower()
                directory.mkdir(exist_ok=True)
                safe_env[f"XDG_{kind}_HOME"] = str(directory)
            config_dir = isolated / "config" / "opencode"
            config_dir.mkdir(exist_ok=True)
            config = config_dir / "opencode.json"
            config.write_text(
                json.dumps(build_opencode_ollama_config(models=(self.model[7:],), major=major))
            )
            safe_env.update(
                OPENCODE_CONFIG=str(config),
                OPENCODE_DISABLE_AUTOUPDATE="true",
                OPENCODE_DISABLE_MODELS_FETCH="true",
                OPENCODE_DISABLE_FREE_MODELS="true",
                OPENCODE_DISABLE_PROJECT_CONFIG="true",
                OPENCODE_CONFIG_PROJECT_DISABLE="true",
                OPENCODE_DISABLE_CLAUDE_CODE="true",
                TMPDIR=str(isolated),
            )
            allowed_dirs = [isolated]

        try:
            proc = run_sandboxed_subprocess(
                cmd,
                cwd=worktree,
                env=safe_env,
                timeout=self.timeout,
                allowed_write_dirs=allowed_dirs,
                extra_denied_paths=self.extra_denied_paths,
                loopback_only=local,
            )
        except SecurityViolationError as exc:
            self.last_session = OpenCodeSessionState(
                session_id=resume_session_id,
                provider="opencode",
                model=self.model,
                quota_group=self.quota_group,
                exit_code=126,
                error_category="permission_denied",
            )
            return CodexProcessResult("", 126, "", str(exc), transport_error=str(exc))
        except subprocess.TimeoutExpired:
            self.last_session = OpenCodeSessionState(
                session_id=resume_session_id,
                provider="opencode",
                model=self.model,
                quota_group=self.quota_group,
                exit_code=124,
                error_category="timeout",
            )
            return CodexProcessResult("", 124, "", "opencode timed out", transport_error="timeout")

        session_id = resume_session_id
        messages: list[str] = []
        effective_rc = proc.returncode
        json_err_msg: str | None = None
        retry_after_s: float | None = None

        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                evt = json.loads(line)
                if isinstance(evt, dict) and isinstance(evt.get("sessionID"), str):
                    session_id = evt["sessionID"]
                if isinstance(evt, dict) and isinstance(evt.get("text"), str):
                    messages.append(evt["text"])
                if (
                    isinstance(evt, dict)
                    and evt.get("type") == "text"
                    and isinstance(evt.get("part"), dict)
                ):
                    if isinstance(evt["part"].get("text"), str):
                        messages.append(evt["part"]["text"])
                if isinstance(evt, dict) and evt.get("type") == "error":
                    err_obj = evt.get("error") if isinstance(evt.get("error"), dict) else {}
                    effective_rc = int(err_obj.get("status") or 1)
                    json_err_msg = str(
                        err_obj.get("message") or evt.get("message") or "opencode error"
                    )
                    if isinstance(err_obj.get("retryAfterMs"), (int, float)):
                        retry_after_s = round(float(err_obj["retryAfterMs"]) / 1000.0, 2)
                        json_err_msg = f"{json_err_msg} (retry_after={retry_after_s}s)"
            except ValueError:
                continue

        err_cat: str | None = None
        err_text = json_err_msg or proc.stderr or proc.stdout
        if effective_rc != 0:
            classified = classify_error(
                err_text,
                exit_code=effective_rc,
                http_status=effective_rc if effective_rc >= 400 else None,
            )
            err_cat = classified.category.value

        self.last_session = OpenCodeSessionState(
            session_id=session_id,
            provider="opencode",
            model=self.model,
            quota_group=self.quota_group,
            exit_code=effective_rc,
            error_category=err_cat,
            retry_after_seconds=retry_after_s,
        )
        return CodexProcessResult(
            f"opencode run --model {self.model}",
            effective_rc,
            proc.stdout,
            json_err_msg or proc.stderr,
            final_message="\n".join(messages),
            transport_error=(json_err_msg or proc.stderr) if effective_rc != 0 else None,
        )
