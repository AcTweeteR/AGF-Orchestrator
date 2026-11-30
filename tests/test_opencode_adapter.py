"""Tests for OpenCodeAdapter, Ollama config generation, and session/error tracking."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from agf_orchestrator.adapters.opencode import (
    OpenCodeAdapter,
    build_opencode_ollama_config,
)


def test_build_opencode_ollama_config() -> None:
    cfg = build_opencode_ollama_config()
    assert cfg["provider"]["ollama"]["options"]["baseURL"] == "http://127.0.0.1:11434/v1"
    assert "qwen3:14b" in cfg["provider"]["ollama"]["models"]


def test_opencode_adapter_missing_executable_fails_closed(tmp_path: Path) -> None:
    adapter = OpenCodeAdapter(executable="/nonexistent/opencode", model="ollama/qwen3:14b")
    assert adapter.is_available() is False
    res = adapter.execute("hello", str(tmp_path))
    assert res.exit_code == 127
    assert adapter.last_session is not None
    assert adapter.last_session.error_category == "model_unavailable"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the loopback-only Seatbelt profile")
def test_opencode_adapter_mock_script_session_and_resume(tmp_path: Path) -> None:
    fake_cli = tmp_path / "opencode"
    fake_cli.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = '--version' ]; then echo 'opencode v2.4.1'; exit; fi\n"
        "[ \"$OPENCODE_DISABLE_MODELS_FETCH\" = 'true' ] || exit 2\n"
        "[ \"$OPENCODE_DISABLE_PROJECT_CONFIG\" = 'true' ] || exit 2\n"
        '[ -s "$OPENCODE_CONFIG" ] || exit 2\n'
        'echo \'{"sessionID":"ses_abc123","type":"text","part":{"text":"done"}}\'\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    adapter = OpenCodeAdapter(executable=str(fake_cli), model="ollama/qwen3:14b")
    assert adapter.is_available() is True
    res = adapter.execute("implement x", str(tmp_path))
    assert res.exit_code == 0
    assert res.final_message == "done"
    assert adapter.last_session is not None
    assert adapter.last_session.session_id == "ses_abc123"
