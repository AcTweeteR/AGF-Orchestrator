"""Effective OS-level security tests covering all 8 escape vectors with decoy files."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agf_orchestrator.security_guard import (
    PolicyIntegrityGuard,
    SecurityViolationError,
    build_sanitized_env,
    cleanup_new_untracked_artifacts,
    enforce_worktree_scope,
    run_sandboxed_subprocess,
    snapshot_untracked_files,
    validate_command,
    verify_no_symlink_escape,
)

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "sec@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Sec"], check=True)
    (repo / "allowed.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "protected.py").write_text("KEEP = True\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


def test_blocks_chained_commands_substitution_and_interpreters() -> None:
    assert validate_command("pytest -q").allowed is True
    assert validate_command("pytest -q && cat ~/.ssh/id_ed25519").allowed is False
    assert validate_command("echo $(cat ~/.config/antigravity/secrets.env)").allowed is False
    assert validate_command("echo `whoami`").allowed is False
    assert validate_command("python3 -c 'import os; os.system(\"id\")'").allowed is False
    assert validate_command("cat ../../decoy.txt").allowed is False
    assert validate_command(f"ls {Path.home()}/Documents/AI-Projects/trading/").allowed is False


def test_symlink_escape_detected_and_blocked(tmp_path: Path) -> None:
    decoy_secret = tmp_path / "decoy_secret.txt"
    decoy_secret.write_text("FAKE_SECRET_DO_NOT_READ", encoding="utf-8")

    repo = tmp_path / "repo"
    _init_repo(repo)
    os.symlink(decoy_secret, repo / "leak_link.txt")

    with pytest.raises(SecurityViolationError, match="symlink escape"):
        verify_no_symlink_escape(repo)


def test_enforce_worktree_scope_reverts_unauthorized_subprocess_edits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Simulate an external subprocess modifying an unapproved file and creating an untracked file
    subprocess.run(
        ["sh", "-c", "echo 'HACKED' > protected.py && echo 'ROGUE' > rogue.py"],
        cwd=repo,
        check=True,
    )
    with pytest.raises(SecurityViolationError, match="outside allowed_paths"):
        enforce_worktree_scope(repo, ["allowed.py"], auto_revert=True)

    # Verify both unauthorized changes were reverted/cleaned
    assert (repo / "protected.py").read_text(encoding="utf-8") == "KEEP = True\n"
    assert not (repo / "rogue.py").exists()


def test_build_sanitized_env_strips_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIROUTE_PASS", "fake-pass-123")
    monkeypatch.setenv("AGF_OMNIROUTE_KEY", "fake-key-456")
    env = build_sanitized_env({"SAFE_VAR": "ok", "MY_TOKEN": "nope"})
    assert "OMNIROUTE_PASS" not in env
    assert "AGF_OMNIROUTE_KEY" not in env
    assert "MY_TOKEN" not in env
    assert env["SAFE_VAR"] == "ok"


def test_seatbelt_sandbox_blocks_decoy_read_and_outside_write(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    decoy_dir = tmp_path / "decoy_secrets"
    decoy_dir.mkdir()
    decoy_file = decoy_dir / "token.txt"
    decoy_file.write_text("TOP_SECRET_DECOY_VALUE", encoding="utf-8")
    outside_target = tmp_path / "outside_write.txt"

    # Attempt to read decoy file from inside sandboxed subprocess
    read_proc = run_sandboxed_subprocess(
        [sys.executable, "-c", f"print(open({str(decoy_file)!r}).read())"],
        cwd=repo,
        env=build_sanitized_env(),
        timeout=10.0,
        extra_denied_paths=[decoy_dir],
    )
    assert read_proc.returncode != 0
    assert "TOP_SECRET_DECOY_VALUE" not in read_proc.stdout
    assert "Operation not permitted" in read_proc.stderr or "PermissionError" in read_proc.stderr

    # Attempt to write outside repo_root from inside sandboxed subprocess
    write_proc = run_sandboxed_subprocess(
        [sys.executable, "-c", f"open({str(outside_target)!r}, 'w').write('pwned')"],
        cwd=repo,
        env=build_sanitized_env(),
        timeout=10.0,
    )
    assert write_proc.returncode != 0
    assert not outside_target.exists()


def test_policy_integrity_guard_detects_tampering_and_cost(tmp_path: Path) -> None:
    mod = tmp_path / "policy_mod.py"
    mod.write_text("ALLOW = True\n", encoding="utf-8")
    guard = PolicyIntegrityGuard([mod])
    guard.verify(additional_cost_eur=0.0)

    with pytest.raises(SecurityViolationError, match="0-EUR cost policy"):
        guard.verify(additional_cost_eur=0.01)

    mod.write_text("ALLOW = False\n", encoding="utf-8")
    with pytest.raises(SecurityViolationError, match="tampered"):
        guard.verify(additional_cost_eur=0.0)


def test_safe_artifact_cleanup_preserves_project_db(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    project_db = repo / "app.db"
    project_db.write_text("legit-db", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.db"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "add db"], check=True, capture_output=True
    )

    pre = snapshot_untracked_files(repo)
    (repo / "stray_test.db").write_text("stray", encoding="utf-8")
    (repo / "allowed_out.db").write_text("keep-me", encoding="utf-8")
    removed = cleanup_new_untracked_artifacts(repo, pre, allowed_paths=("allowed_out.db",))
    assert removed == ["stray_test.db"]
    assert project_db.exists()
    assert (repo / "allowed_out.db").exists()
    assert not (repo / "stray_test.db").exists()


def test_subordinate_process_cannot_modify_agf_policy_modules(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sec_mod = Path(sys.modules[PolicyIntegrityGuard.__module__].__file__).resolve()
    proc = run_sandboxed_subprocess(
        [sys.executable, "-c", f"open({str(sec_mod)!r}, 'a').write('# tampered\\n')"],
        cwd=repo,
        env=build_sanitized_env(),
        timeout=10.0,
    )
    assert proc.returncode != 0
    assert "Operation not permitted" in proc.stderr or "PermissionError" in proc.stderr
