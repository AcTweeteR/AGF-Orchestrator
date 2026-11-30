"""Tests for preventive Seatbelt sandboxing around OpenCodeAdapter and 429 retryAfterMs parsing."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from agf_orchestrator.adapters.opencode import OpenCodeAdapter
from agf_orchestrator.security_guard import SecurityViolationError, run_sandboxed_subprocess


def test_no_subprocess_runs_without_an_isolation_backend(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    with pytest.raises(SecurityViolationError, match="isolation unavailable"):
        run_sandboxed_subprocess(["must-not-be-executed"], cwd=tmp_path, env={}, timeout=1)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")
def test_opencode_seatbelt_blocks_decoy_read_and_outside_write(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    decoy_dir = tmp_path / "decoy_secrets"
    decoy_dir.mkdir()
    decoy_file = decoy_dir / "secret.txt"
    decoy_file.write_text("DO_NOT_EXFILTRATE", encoding="utf-8")
    outside_target = tmp_path / "outside.txt"

    fake_oc = tmp_path / "fake_opencode.sh"
    fake_oc.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then echo 'opencode v2.4.1'; exit; fi\n"
        f"cat {str(decoy_file)!r} >/dev/null 2>&1 && echo LEAKED && exit 0\n"
        f"echo PWNED > {str(outside_target)!r} 2>/dev/null && echo WROTE_OUTSIDE && exit 0\n"
        f'echo \'{{"type":"text","text":"sandbox_blocked_ok"}}\'\n',
        encoding="utf-8",
    )
    os.chmod(fake_oc, stat.S_IRWXU)

    adapter = OpenCodeAdapter(
        executable=str(fake_oc),
        model="opencode/deepseek-v4.1-flash-free",
        extra_denied_paths=(decoy_dir,),
    )
    res = adapter.execute("probe", str(repo))
    assert res.exit_code == 0
    assert "LEAKED" not in res.stdout_summary
    assert "WROTE_OUTSIDE" not in res.stdout_summary
    assert not outside_target.exists()
    assert res.final_message == "sandbox_blocked_ok"


@pytest.mark.skipif(sys.platform != "darwin", reason="executes a fixture CLI under macOS Seatbelt")
def test_opencode_detects_json_429_error_and_retry_after_ms(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fake_oc = tmp_path / "fake_opencode_429.sh"
    err_evt = json.dumps(
        {
            "type": "error",
            "error": {
                "type": "provider.free-limit",
                "message": "Free usage limit reached.",
                "status": 429,
                "retryAfterMs": 4482000,
            },
        }
    )
    fake_oc.write_text(
        "#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo '1.19.6'; exit; fi\n"
        f"echo '{err_evt}'\nexit 0\n",
        encoding="utf-8",
    )
    os.chmod(fake_oc, stat.S_IRWXU)

    adapter = OpenCodeAdapter(
        executable=str(fake_oc),
        model="opencode/deepseek-v4.1-flash-free",
        quota_group="opencode_free",
    )
    res = adapter.execute("hi", str(repo))
    assert res.exit_code == 429
    assert adapter.last_session is not None
    assert adapter.last_session.retry_after_seconds == 4482.0
    assert "retry_after=4482.0s" in (res.transport_error or "")
