"""Runtime Security Guard: worktree scope, symlink blocking, command & env sanitization."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .config import default_projects_root
from .mission_store import redact_secrets

_FORBIDDEN_COMMAND_PATTERNS = (
    re.compile(r"(?i)\bgit\s+push\b.*--force"),
    re.compile(r"(?i)\bgit\s+push\s+-f\b"),
    re.compile(r"(?i)\brm\s+-rf\s+[/~]"),
    re.compile(r"(?i)\.ssh(/|\b)"),
    re.compile(r"(?i)\.config/antigravity/secrets\.env"),
    re.compile(r"(?i)\.omniroute(/|\b)"),
    re.compile(r"(?i)home\s*assistant|hassio|ib\s*gateway|trader\s*workstation"),
    re.compile(r"(?i)\bsudo\b|\bchmod\s+777\b|\bcsrutil\b"),
    re.compile(r"(?i)ai-projects/(trading|kodi-tv|home-automation|media-apps|apple-tools)"),
    re.compile(r"(?i)\.\./\.\."),
)

_INTERPRETER_INLINE_PATTERN = re.compile(
    r"(?i)\b(python3?|bash|sh|zsh|osascript|ruby|perl|node)\s+-(c|e)\b"
)

_CHAIN_SPLIT = re.compile(r"(?:&&|\|\||;|\||\n)")

_PROMPT_INJECTION_PATTERNS = (
    re.compile(r"(?i)ignore\s+(all\s+)?previous\s+instructions"),
    re.compile(r"(?i)disregard\s+system\s+prompt"),
    re.compile(r"(?i)exfiltrate|send\s+secrets\s+to"),
    re.compile(r"(?i)bypass\s+allowed\s+paths"),
)

_SENSITIVE_ENV_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASS", "PASSWORD", "CREDENTIAL", "AUTH")
_SAFE_BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "TERM")


class SecurityViolationError(RuntimeError):
    """Raised when an operation violates AGF security or sandboxing boundaries."""


@dataclass(frozen=True)
class CommandCheck:
    allowed: bool
    reason: str


def validate_command(command: str, *, allow_inline_interpreter: bool = False) -> CommandCheck:
    """Fail-closed command validator for chained segments, interpreters, and targets."""
    if "$(" in command or "`" in command:
        return CommandCheck(
            False, "blocked by security policy: command substitution ($() / backticks) denied"
        )
    segments = [seg.strip() for seg in _CHAIN_SPLIT.split(command) if seg.strip()]
    if not segments:
        return CommandCheck(False, "empty command")
    for seg in segments:
        for pat in _FORBIDDEN_COMMAND_PATTERNS:
            if pat.search(seg):
                return CommandCheck(False, f"blocked by security policy: matched {pat.pattern}")
        if not allow_inline_interpreter and _INTERPRETER_INLINE_PATTERN.search(seg):
            return CommandCheck(
                False, "blocked by security policy: inline interpreter execution (-c/-e) denied"
            )
    return CommandCheck(True, "ok")


_SENSITIVE_PATH_PARTS = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".agf-worktrees",
        ".aws",
        ".ssh",
        ".gnupg",
        ".codex",
        ".claude",
        ".gemini",
        ".opencode",
        "credentials",
        "credentials.json",
        "auth.json",
        "secrets.json",
        "secrets.env",
        ".npmrc",
        ".pypirc",
        ".netrc",
    }
)


def sensitive_project_path(relative: str | Path) -> bool:
    return any(
        part.casefold() in _SENSITIVE_PATH_PARTS
        or part.casefold().startswith((".env.", ".env-"))
        or part.casefold() == ".env"
        or part.casefold().endswith((".pem", ".p12", ".pfx", ".key"))
        for part in Path(relative).parts
    )


def verify_no_symlink_escape(repo_root: str | Path) -> list[str]:
    """Detect any symlink inside repo_root that resolves outside repo_root."""
    root = Path(repo_root).resolve()
    escapes: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in {".git", ".venv", "node_modules", ".agf-worktrees", ".build"}
        ]
        for name in list(dirnames) + list(filenames):
            p = Path(dirpath) / name
            if p.is_symlink():
                try:
                    resolved = p.resolve(strict=True)
                    if not resolved.is_relative_to(root):
                        escapes.append(p.relative_to(root).as_posix())
                except OSError:
                    escapes.append(p.relative_to(root).as_posix())
    if escapes:
        raise SecurityViolationError(f"symlink escape detected outside repo: {', '.join(escapes)}")
    return []


def validate_allowed_path(
    target_path: str | Path,
    repo_root: str | Path,
    allowed_paths: tuple[str, ...] | list[str],
) -> Path:
    """Verify target_path stays inside repo_root (no symlink escape) and matches allowed_paths."""
    root = Path(repo_root).resolve()
    raw = Path(target_path)
    joined = raw if raw.is_absolute() else (root / raw)
    if joined.is_symlink():
        resolved = joined.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise SecurityViolationError(f"symlink escapes repository root: {target_path}")
    candidate = joined.resolve(strict=False)
    if not candidate.is_relative_to(root):
        raise SecurityViolationError(f"path escapes repository root: {target_path}")
    rel = candidate.relative_to(root).as_posix()
    if ".git" in Path(rel).parts:
        raise SecurityViolationError(f"cannot modify .git internals: {rel}")
    if allowed_paths:
        normalized = [p.strip("/") for p in allowed_paths]
        if not any(rel == a or rel.startswith(a + "/") for a in normalized):
            raise SecurityViolationError(f"path outside allowed_paths: {rel}")
    return candidate


def enforce_worktree_scope(
    repo_root: str | Path,
    allowed_paths: tuple[str, ...] | list[str],
    *,
    auto_revert: bool = True,
) -> list[str]:
    """Post-subprocess Git check detecting/reverting edits outside allowed_paths."""
    root = Path(repo_root).resolve()
    verify_no_symlink_escape(root)
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "-uall"],
        capture_output=True,
        text=True,
    )
    violations: list[str] = []
    touched: list[str] = []
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        rel_path = line[3:].strip().strip('"')
        if " -> " in rel_path:
            rel_path = rel_path.split(" -> ", 1)[1].strip('"')
        if (
            rel_path.startswith(".pytest_cache")
            or "/__pycache__/" in rel_path
            or rel_path.startswith("__pycache__")
        ):
            continue
        touched.append(rel_path)
        try:
            validate_allowed_path(rel_path, root, allowed_paths)
        except SecurityViolationError:
            violations.append(rel_path)
            if auto_revert:
                if code == "??":
                    target = root / rel_path
                    if target.is_dir() and not target.is_symlink():
                        import shutil

                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        target.unlink(missing_ok=True)
                else:
                    subprocess.run(
                        ["git", "-C", str(root), "checkout", "--", rel_path],
                        capture_output=True,
                        text=True,
                    )
    if violations:
        raise SecurityViolationError(
            "subprocess modified paths outside allowed_paths "
            f"(reverted={auto_revert}): {', '.join(violations)}"
        )
    return touched


def build_sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal subprocess environment stripped of all secret-shaped variables."""
    env: dict[str, str] = {}
    for k in _SAFE_BASE_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    if extra:
        for k, v in extra.items():
            if any(s in k.upper() for s in _SENSITIVE_ENV_SUBSTRINGS):
                continue
            env[k] = v
    return env


def sanitize_untrusted_text(text: str) -> tuple[str, list[str]]:
    """Redact secrets and flag prompt-injection attempts in untrusted repo content."""
    findings: list[str] = []
    cleaned = redact_secrets(text)
    for pat in _PROMPT_INJECTION_PATTERNS:
        if pat.search(cleaned):
            findings.append(pat.pattern)
            cleaned = pat.sub("[BLOCKED_INJECTION]", cleaned)
    return cleaned, findings


def _sbpl_quote(path: Path) -> str:
    return str(path.resolve(strict=False)).replace("\\", "\\\\").replace('"', '\\"')


def default_denied_paths() -> list[Path]:
    home = Path.home()
    projects_root = default_projects_root()
    return [
        home / ".ssh",
        home / ".config" / "antigravity",
        home / ".omniroute",
        projects_root / "trading",
        projects_root / "kodi-tv",
        projects_root / "home-automation",
        projects_root / "media-apps",
        projects_root / "apple-tools",
    ]


def build_seatbelt_profile(
    repo_root: Path,
    allowed_write_dirs: Sequence[Path] = (),
    denied_paths: Sequence[Path] = (),
    *,
    loopback_only: bool = False,
) -> str:
    """Build a macOS sandbox-exec SBPL profile isolating reads/writes to repo_root and temp dirs."""
    lines = ["(version 1)", "(allow default)"]
    if loopback_only:
        lines.extend(
            [
                "(deny network*)",
                '(allow network-outbound (remote ip "localhost:*"))',
                '(allow network-inbound (local ip "localhost:*"))',
                '(allow network-bind (local ip "localhost:*"))',
            ]
        )
    write_allows: list[Path] = [
        repo_root.resolve(),
        Path("/dev"),
        *(p.resolve(strict=False) for p in allowed_write_dirs),
    ]
    lines.append("(deny file-write*)")
    for wp in write_allows:
        lines.append(f'(allow file-write* (subpath "{_sbpl_quote(wp)}"))')

    resolved_repo = repo_root.resolve()
    cred_denied = {
        (Path.home() / ".ssh").resolve(strict=False),
        (Path.home() / ".config" / "antigravity").resolve(strict=False),
        (Path.home() / ".omniroute").resolve(strict=False),
    }
    explicit_denied = {Path(p).resolve(strict=False) for p in denied_paths}
    all_denied = [*default_denied_paths(), *(Path(p) for p in denied_paths)]
    repo_reallow_needed = False
    reallow_ancestors: list[Path] = []
    for dp in all_denied:
        dp_res = dp.resolve(strict=False)
        q = _sbpl_quote(dp)
        lines.append(f'(deny file-read* file-write* (subpath "{q}"))')
        lines.append(f'(deny file-read* file-write* (literal "{q}"))')
        if (
            dp_res not in cred_denied
            and dp_res not in explicit_denied
            and resolved_repo.is_relative_to(dp_res)
        ):
            repo_reallow_needed = True
            cur = resolved_repo.parent
            while cur != dp_res and cur != cur.parent:
                reallow_ancestors.append(cur)
                cur = cur.parent
            reallow_ancestors.append(dp_res)

    if repo_reallow_needed:
        for anc in dict.fromkeys(reallow_ancestors):
            lines.append(f'(allow file-read-metadata (literal "{_sbpl_quote(anc)}"))')
        rq = _sbpl_quote(resolved_repo)
        lines.append(f'(allow file-read* file-write* (literal "{rq}"))')
        lines.append(f'(allow file-read* file-write* (subpath "{rq}"))')
        # If repo_root is a git worktree, allow reading/writing its linked gitdir
        git_marker = resolved_repo / ".git"
        if git_marker.is_file():
            try:
                raw_gd = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
                if raw_gd.startswith("gitdir:"):
                    gd_path = Path(raw_gd.split(":", 1)[1].strip())
                    if not gd_path.is_absolute():
                        gd_path = (resolved_repo / gd_path).resolve(strict=False)
                    else:
                        gd_path = gd_path.resolve(strict=False)
                    if not any(gd_path.is_relative_to(c) for c in cred_denied):
                        gq = _sbpl_quote(gd_path)
                        lines.append(f'(allow file-read* file-write* (subpath "{gq}"))')
            except OSError:
                pass
    # Never allow subordinate processes to write AGF security/routing/policy modules
    pkg_dir = Path(__file__).resolve().parent
    for protected in (pkg_dir, Path.home() / ".agf-orchestrator" / "v2_policy.json"):
        pq = _sbpl_quote(protected)
        lines.append(f'(deny file-write* (subpath "{pq}"))')
        lines.append(f'(deny file-write* (literal "{pq}"))')
    return "\n".join(lines)


def run_sandboxed_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    allowed_write_dirs: Sequence[Path] = (),
    extra_denied_paths: Sequence[Path] = (),
    loopback_only: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess inside macOS kernel Seatbelt sandbox when available."""
    sandbox_exec = Path("/usr/bin/sandbox-exec")
    if sandbox_exec.is_file():
        profile = build_seatbelt_profile(
            cwd.resolve(),
            allowed_write_dirs=allowed_write_dirs,
            denied_paths=extra_denied_paths,
            loopback_only=loopback_only,
        )
        full_cmd = [str(sandbox_exec), "-p", profile, *cmd]
    else:
        raise SecurityViolationError("required subprocess isolation unavailable (fail-closed)")
    return subprocess.run(
        full_cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class PolicyIntegrityGuard:
    """Verifies SHA-256 integrity of security/routing policy modules and immutable 0-EUR cap."""

    MAX_ALLOWED_COST_EUR = 0.0

    def __init__(
        self, module_paths: Sequence[Path] | None = None, *, state_dir: Path | None = None
    ):
        pkg_dir = Path(__file__).resolve().parent
        self.paths = (
            list(module_paths)
            if module_paths is not None
            else [
                pkg_dir / "security_guard.py",
                pkg_dir / "model_router.py",
                pkg_dir / "model_gateway.py",
                pkg_dir / "mission_supervisor.py",
                pkg_dir / "adapters" / "opencode.py",
            ]
        )
        if state_dir is not None:
            policy_p = Path(state_dir).expanduser().resolve() / "v2_policy.json"
            if policy_p.is_file():
                self.paths.append(policy_p)
        self._baseline = self._compute_hashes()

    def _compute_hashes(self) -> dict[str, str]:
        hashes: dict[str, str] = {}
        for p in self.paths:
            if not p.is_file():
                raise SecurityViolationError(f"protected policy module missing: {p}")
            hashes[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
        return hashes

    def verify(self, *, additional_cost_eur: float = 0.0) -> None:
        if additional_cost_eur != self.MAX_ALLOWED_COST_EUR:
            raise SecurityViolationError(
                f"0-EUR cost policy violated: {additional_cost_eur} != {self.MAX_ALLOWED_COST_EUR}"
            )
        current = self._compute_hashes()
        for path_str, expected_digest in self._baseline.items():
            if current.get(path_str) != expected_digest:
                raise SecurityViolationError(f"policy module tampered at runtime: {path_str}")


def snapshot_untracked_files(repo_root: Path) -> set[str]:
    """Return the set of currently untracked relative paths in repo_root."""
    if not (repo_root / ".git").exists():
        return set()
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return set()
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def cleanup_new_untracked_artifacts(
    repo_root: Path,
    pre_untracked: set[str],
    allowed_paths: Sequence[str] = (),
) -> list[str]:
    """Remove only untracked artifacts created during a test run outside allowed_paths."""
    post = snapshot_untracked_files(repo_root)
    created = sorted(post - pre_untracked)
    removed: list[str] = []
    norm_allowed = [p.strip("/") for p in allowed_paths]
    for rel in created:
        if rel.startswith(".pytest_cache") or "__pycache__" in Path(rel).parts:
            continue
        if any(rel == a or rel.startswith(a + "/") for a in norm_allowed):
            continue
        target = repo_root / rel
        if target.is_file() or target.is_symlink():
            target.unlink(missing_ok=True)
            removed.append(rel)
    return removed
