import os
import subprocess
import time

import pytest

from agf_orchestrator.adapters import codex as codex_module
from agf_orchestrator.adapters.codex import (
    SAFE_ENV_KEYS,
    CodexAdapter,
    CodexInvocationProfile,
    _read_verified_final_message,
    discover_invocation_profile,
    redact_secrets,
    resolve_codex_executable,
)


def fake_version_executable(tmp_path, name="fake-codex", *, version_exit=0):
    executable = tmp_path / name
    executable.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  exit {version_exit}\n"
        "fi\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--output-last-message" ]; then '
        'sleep 0.1; printf \'{"status":"APPROVE","summary":"ok",'
        '"findings":[]}\n\' > "$2"; shift 2; else shift; fi\n'
        "done\n"
    )
    executable.chmod(0o755)
    return executable


def test_instruction_is_self_contained():
    instruction = CodexAdapter().build_instruction(
        repository="/repo",
        task_id="task-001",
        title="Update file",
        objective="Update the approved file",
        allowed_paths=["allowed.txt"],
        acceptance_criteria=["the file is updated"],
        validation_commands=["git diff --check"],
        stop_conditions=["scope expansion"],
    )
    assert "/repo" in instruction
    assert "task-001" in instruction
    assert "allowed.txt" in instruction
    assert "git diff --check" in instruction
    assert "scope expansion" in instruction


def test_secret_redaction():
    value = "API_KEY=sk-test-secret-value token=ghp_12345678901234567890"
    redacted = redact_secrets(value)
    assert "sk-test-secret-value" not in redacted
    assert "ghp_12345678901234567890" not in redacted
    assert "[REDACTED]" in redacted


def test_fake_executable_captures_output(tmp_path):
    fake = tmp_path / "fake-codex"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then printf \'codex-test 1.0\\n\'; exit 0; fi\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--output-last-message" ]; then '
        "sleep 0.1; printf 'final\\n' > \"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "printf 'fake stdout\\n'\n"
        "printf 'OpenAI Codex v1.2.3 (research preview)\\n--------\\n"
        "model: test-model\\nprovider: test-provider\\n--------\\n"
        "fake stderr\\n' >&2\n"
    )
    fake.chmod(0o755)
    result = CodexAdapter(
        executable=str(fake), timeout=2, profile=CodexInvocationProfile()
    ).execute("instruction", str(tmp_path))
    assert result.exit_code == 0
    assert "fake stdout" in result.stdout_summary
    assert "fake stderr" in result.stderr_summary
    assert result.invocation_verified is True
    assert result.output_last_message_fresh is True
    assert result.execution_observation["observed"] == {
        "model": "test-model",
        "provider": "test-provider",
        "cli_version": "1.2.3",
    }
    assert result.execution_observation["timeout_seconds"] == 2
    assert result.execution_observation["elapsed_seconds"] > 0
    assert result.execution_observation["exit_code"] == 0


@pytest.mark.parametrize(
    "stderr",
    [
        "model: invented\nprovider: invented\n",
        "OpenAI Codex v1.2\n--------\nmodel: first\nmodel: second\n--------\n",
        "OpenAI Codex v1.2\n--------\nmodel: invalid value\nmodel: second\n--------\n",
        "OpenAI Codex vsk-abcdefghijklmnop\n--------\nworkdir: /private\n--------\n",
        "OpenAI Codex v1.2\n--------\nmodel: sk-abcdefghijklmnop\n--------\n",
        "OpenAI Codex v1.2\n--------\nworkdir: /private\n--------\n"
        "user\nmodel: invented\nprovider: invented\n",
    ],
)
def test_execution_observation_never_uses_agent_text_or_ambiguous_model(stderr):
    observation = codex_module._execution_observation(
        stderr,
        timeout=3,
        elapsed=1,
        exit_code=1,
        timed_out=False,
    )
    assert observation["observed"]["model"] == "UNKNOWN"
    assert observation["observed"]["provider"] == "UNKNOWN"
    assert "private" not in str(observation)
    assert "abcdefghijklmnop" not in str(observation)
    assert observation["token_usage"] == "UNKNOWN"


def test_timeout_retains_observation_without_transcript(tmp_path, monkeypatch):
    executable = fake_version_executable(tmp_path)
    original = codex_module.subprocess.run

    def timeout(command, **kwargs):
        if command[-1] == "--version":
            return original(command, **kwargs)
        raise subprocess.TimeoutExpired(
            command,
            3,
            stderr=(
                b"OpenAI Codex v1.2.3\n--------\nmodel: test-model\n"
                b"provider: test-provider\n--------\nuser\nsecret transcript"
            ),
        )

    monkeypatch.setattr(codex_module.subprocess, "run", timeout)
    result = CodexAdapter(str(executable), timeout=3, profile=CodexInvocationProfile()).execute(
        "instruction",
        str(tmp_path),
    )
    assert result.execution_observation["observed"]["model"] == "test-model"
    assert result.execution_observation["timed_out"]
    assert result.execution_observation["exit_code"] is None
    assert "secret transcript" not in str(result.execution_observation)


def test_missing_output_last_message_is_precise(tmp_path):
    fake = tmp_path / "fake-codex"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    result = CodexAdapter(str(fake), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.transport_error == "CODEX_FINAL_MESSAGE_MISSING"
    assert "output-last-message created: no" in result.transport_evidence


def test_nonzero_exit_with_fresh_final_message_is_process_failure(tmp_path):
    fake = tmp_path / "fake-codex"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then printf \'codex-test 1.0\\n\'; exit 0; fi\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--output-last-message" ]; then '
        "sleep 0.1; printf '{}\\n' > \"$2\"; shift 2; else shift; fi\n"
        "done\nexit 7\n"
    )
    fake.chmod(0o755)
    result = CodexAdapter(str(fake), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.transport_error == "CODEX_PROCESS_FAILED"
    assert result.final_message == "{}\n"


def test_unresolved_executable_has_precise_error(tmp_path):
    result = CodexAdapter(str(tmp_path / "missing"), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.transport_error == "CODEX_EXECUTABLE_NOT_FOUND"
    assert result.process_started is False


def test_explicit_valid_path_is_used_and_canonicalized(tmp_path):
    executable = fake_version_executable(tmp_path)
    resolution = resolve_codex_executable(str(executable))
    assert resolution.path == str(executable.resolve())
    assert resolution.source == "explicit"
    assert resolution.error is None
    assert "explicit path requested: yes" in resolution.evidence
    assert "version probe passed: yes" in resolution.evidence


def test_valid_executable_outside_path_works(tmp_path, monkeypatch):
    executable = fake_version_executable(tmp_path)
    monkeypatch.setattr(codex_module.shutil, "which", lambda name: None)
    resolution = resolve_codex_executable(str(executable))
    assert resolution.path == str(executable.resolve())


def test_known_macos_chatgpt_fallback_works(tmp_path, monkeypatch):
    executable = fake_version_executable(tmp_path)
    monkeypatch.setattr(codex_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(codex_module, "MACOS_CODEX_EXECUTABLE", str(executable))
    resolution = resolve_codex_executable()
    assert resolution.path == str(executable.resolve())
    assert resolution.source == "macos-chatgpt"


def test_missing_explicit_path_does_not_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_module.shutil, "which", lambda name: pytest.fail("fallback used"))
    monkeypatch.setattr(codex_module, "MACOS_CODEX_EXECUTABLE", str(tmp_path / "fallback"))
    resolution = resolve_codex_executable(str(tmp_path / "missing"))
    assert resolution.error == "CODEX_EXECUTABLE_NOT_FOUND"
    assert resolution.source == "explicit"


def test_empty_explicit_configuration_has_distinct_error():
    resolution = resolve_codex_executable("")
    assert resolution.error == "CODEX_EXECUTABLE_NOT_CONFIGURED"


def test_symlink_escape_is_rejected(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    executable = fake_version_executable(outside)
    link = approved / "link"
    link.symlink_to(executable)
    resolution = resolve_codex_executable(str(link))
    assert resolution.error == "CODEX_EXECUTABLE_NOT_REGULAR_FILE"


def test_non_executable_file_and_directory_are_rejected(tmp_path):
    file_path = tmp_path / "not-executable"
    file_path.write_text("content")
    directory = tmp_path / "directory"
    directory.mkdir()
    assert resolve_codex_executable(str(file_path)).error == "CODEX_EXECUTABLE_NOT_EXECUTABLE"
    assert resolve_codex_executable(str(directory)).error == "CODEX_EXECUTABLE_NOT_REGULAR_FILE"


def test_version_probe_failure_is_rejected(tmp_path):
    executable = fake_version_executable(tmp_path, version_exit=7)
    resolution = resolve_codex_executable(str(executable))
    assert resolution.error == "CODEX_EXECUTABLE_VERSION_PROBE_FAILED"


def test_path_resolution_remains_supported(tmp_path, monkeypatch):
    executable = fake_version_executable(tmp_path)
    monkeypatch.setattr(codex_module.shutil, "which", lambda name: str(executable))
    resolution = resolve_codex_executable()
    assert resolution.path == str(executable.resolve())
    assert resolution.source == "PATH"


def test_sanitized_environment_does_not_remove_explicit_resolution(monkeypatch, tmp_path):
    executable = fake_version_executable(tmp_path)
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "codex-cli 0.146.0-alpha.9.2\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(codex_module.subprocess, "run", fake_run)
    monkeypatch.setenv("TOKEN_SHOULD_NOT_PASS", "secret")
    result = CodexAdapter(str(executable), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.executable_resolved is True
    assert captured["command"][0] == str(executable.resolve())
    assert "TOKEN_SHOULD_NOT_PASS" not in captured["env"]


def test_fresh_output_last_message_verifies_and_is_bounded(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    path = approved / "final.txt"
    started = 1_700_000_000_000_000_000
    path.write_text('{"status":"APPROVE"}')
    fresh = started + 1_000_000_000
    os.utime(path, ns=(fresh, fresh))
    message, error, evidence = _read_verified_final_message(path, approved, started)
    assert error is None
    assert message == '{"status":"APPROVE"}'
    assert "invocation verified: yes" in evidence
    assert "output-last-message bytes: 20" in evidence


def test_stale_preexisting_output_last_message_is_rejected(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    path = approved / "final.txt"
    path.write_text("stale")
    old = time.time_ns() - 10_000_000_000
    os.utime(path, ns=(old, old))
    message, error, _ = _read_verified_final_message(path, approved, time.time_ns())
    assert message is None
    assert error == "CODEX_FINAL_MESSAGE_STALE"


def test_empty_and_missing_output_last_message_are_rejected(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    missing, missing_error, _ = _read_verified_final_message(
        approved / "missing.txt", approved, time.time_ns()
    )
    empty_path = approved / "empty.txt"
    empty_path.touch()
    empty, empty_error, _ = _read_verified_final_message(
        empty_path, approved, time.time_ns() - 1_000_000_000
    )
    assert missing is None and missing_error == "CODEX_FINAL_MESSAGE_MISSING"
    assert empty is None and empty_error == "CODEX_FINAL_MESSAGE_EMPTY"


def test_output_outside_approved_directory_is_rejected(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("final")
    message, error, _ = _read_verified_final_message(outside, approved, time.time_ns())
    assert message is None
    assert error == "CODEX_FINAL_MESSAGE_UNREADABLE"


def test_output_mtime_before_invocation_is_rejected(tmp_path):
    approved = tmp_path / "approved"
    approved.mkdir()
    path = approved / "final.txt"
    path.write_text("final")
    old = time.time_ns() - 1_000_000
    os.utime(path, ns=(old, old))
    message, error, _ = _read_verified_final_message(path, approved, time.time_ns())
    assert message is None
    assert error == "CODEX_FINAL_MESSAGE_STALE"


def test_safe_environment_allowlist_excludes_secret_variables(monkeypatch, tmp_path):
    captured = {}

    def fake_run(command, **kwargs):
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("TOKEN_SHOULD_NOT_PASS", "secret")
    monkeypatch.setattr(codex_module.subprocess, "run", fake_run)
    fake = fake_version_executable(tmp_path)
    CodexAdapter(executable=str(fake), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert set(captured["env"]) <= SAFE_ENV_KEYS
    assert "TOKEN_SHOULD_NOT_PASS" not in captured["env"]
    assert "PATH" in captured["env"]


def test_configured_codex_home_reaches_the_child_process(monkeypatch, tmp_path):
    # This regression tests environment forwarding. Filesystem clock granularity
    # must not turn a fast shell fixture into an unrelated freshness failure.
    monkeypatch.setattr(
        "agf_orchestrator.adapters.codex.time.time_ns", lambda: 1_700_000_000_000_000_000
    )
    config_home = tmp_path / "configured-home"
    config_home.mkdir()
    (config_home / "config.toml").write_text('model_provider = "example-proxy"\n')
    fake = tmp_path / "config-reading-codex"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then exit 0; fi\n'
        'test -z "$TOKEN_SHOULD_NOT_PASS" || exit 6\n'
        'test -n "$CODEX_HOME" || exit 7\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--output-last-message" ]; then\n'
        '    cat "$CODEX_HOME/config.toml" > "$2"; shift 2\n'
        "  else shift; fi\n"
        "done\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(config_home))
    monkeypatch.setenv("TOKEN_SHOULD_NOT_PASS", "test-only")
    result = CodexAdapter(str(fake), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.exit_code == 0
    assert result.invocation_verified
    assert result.final_message.strip() == 'model_provider = "example-proxy"'


@pytest.mark.parametrize("config_home", [".", "relative/home", "../home", "", "~/home"])
def test_relative_codex_home_blocks_before_any_child_process(monkeypatch, tmp_path, config_home):
    monkeypatch.setenv("CODEX_HOME", config_home)
    fake = fake_version_executable(tmp_path)

    def forbidden_run(*args, **kwargs):
        pytest.fail("Invalid configuration must block even version/help probes")

    monkeypatch.setattr(codex_module.subprocess, "run", forbidden_run)
    result = CodexAdapter(str(fake), profile=CodexInvocationProfile()).execute(
        "instruction", str(tmp_path)
    )
    assert result.human_required
    assert result.transport_error == "CODEX_CONFIGURATION_INVALID"
    assert not result.process_started
    assert discover_invocation_profile(str(fake)) is None
    resolution = resolve_codex_executable(str(fake))
    assert resolution.error == "CODEX_CONFIGURATION_INVALID"


def test_discovery_places_global_flags_before_exec(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[-2:] == ["exec", "--help"]:
            return subprocess.CompletedProcess(
                command, 0, "Run Codex non-interactively\n--sandbox\n--config\n--output-schema", ""
            )
        return subprocess.CompletedProcess(
            command, 0, "exec\n--sandbox\n--config\n--output-schema", ""
        )

    monkeypatch.setattr(codex_module.subprocess, "run", fake_run)
    profile = discover_invocation_profile("codex")
    assert profile is not None
    command = profile.build_command("codex", "instruction")
    assert command.index("-c") < command.index("exec")
    assert calls == [["codex", "--help"], ["codex", "exec", "--help"]]


def test_command_never_emits_unsupported_or_dangerous_flags():
    command = CodexInvocationProfile().build_command("codex", "instruction")
    assert command == [
        "codex",
        "-c",
        'approval_policy="never"',
        "-s",
        "workspace-write",
        "exec",
        "instruction",
    ]
    assert "--dangerously-bypass-approvals-and-sandbox" not in command
    assert "--ask-for-approval" not in command
    assert command.index("-c") < command.index("exec")


def test_command_emits_native_output_schema_when_supplied():
    command = CodexInvocationProfile().build_command(
        "codex", "instruction", output_schema_path="/tmp/schema.json"
    )
    assert command[-3:-1] == ["--output-schema", "/tmp/schema.json"]


def test_discovery_failure_returns_human_required(monkeypatch, tmp_path):
    def fail_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 2, "", "unsupported")

    monkeypatch.setattr(codex_module.subprocess, "run", fail_run)
    result = CodexAdapter(executable="codex").execute("instruction", str(tmp_path))
    assert result.human_required is True
    assert result.exit_code is None


def test_long_structured_final_message_is_not_truncated(tmp_path):
    import json

    started = time.time_ns() - 1_000_000_000
    path = tmp_path / "final.txt"
    original = {
        "tasks": [{"title": "Tarea", "description": "á" * 8000}],
        "password": "example-private-value",
        "note": "authorization: bearer example-private-value",
    }
    path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    message, error, _ = _read_verified_final_message(path, tmp_path, started)
    assert error is None
    parsed = json.loads(message)
    assert parsed["tasks"] == original["tasks"]
    assert parsed["password"] == "[REDACTED]"
    assert "example-private-value" not in message
    assert len(message) > 4000


def test_final_message_rejects_over_limit_without_truncating(tmp_path):
    path = tmp_path / "final.txt"
    path.write_text("x" * 100001)
    message, error, _ = _read_verified_final_message(path, tmp_path, time.time_ns() - 1_000_000_000)
    assert message is None
    assert error == "CODEX_FINAL_MESSAGE_UNREADABLE"


def test_redaction_caps_logs_but_does_not_leak_bearer():
    assert "example-private-value" not in redact_secrets(
        "Authorization: Bearer example-private-value"
    )
    assert len(redact_secrets("x" * 6000)) == 4000
