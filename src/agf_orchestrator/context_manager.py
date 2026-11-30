"""Adaptive Context Manager for AGF v2.

Selects relevant repository context dynamically based on model context window,
task complexity, target allowed_paths, dependency graph, import neighbors,
recent git history, previous errors, and on-demand model context requests.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Sequence

from .mission_models import MissionTask
from .model_router import ProviderCandidate
from .security_guard import sanitize_untrusted_text, sensitive_project_path

_MANIFEST_FILES = ("pyproject.toml", "package.json", "tsconfig.json")
_PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.MULTILINE)
_TS_IMPORT_RE = re.compile(r"""(?:from\s+['"](\.[^'"]+)['"]|require\(\s*['"](\.[^'"]+)['"]\s*\))""")


class AdaptiveContextManager:
    """Builds budgeted, dependency- and import-aware context for mission tasks."""

    def compute_budget_chars(
        self,
        candidate: ProviderCandidate,
        task: MissionTask,
        repo_file_count: int,
    ) -> int:
        """Compute adaptive character budget based on model, task complexity, and repo size."""
        model_low = candidate.model.lower()
        if candidate.adapter == "codex" or (
            candidate.adapter != "ollama" and candidate.context_window >= 190_000
        ):
            base = 42_000
        elif candidate.adapter == "opencode" or (
            candidate.adapter != "ollama" and candidate.context_window >= 120_000
        ):
            base = 28_000
        elif "14b" in model_low or "16b" in model_low:
            base = 13_000
        else:
            base = 8_000

        # Scale gently with task complexity (allowed_paths + depends_on) while respecting ceiling
        complexity_bonus = min(4_000, (len(task.allowed_paths) + len(task.depends_on)) * 500)
        if repo_file_count <= 2 and len(task.allowed_paths) <= 1 and not task.depends_on:
            return max(4_000, int(base * 0.75))
        return min(
            48_000, base + (complexity_bonus if base >= 12_000 else min(1_500, complexity_bonus))
        )

    def parse_context_request(self, raw_output: str) -> list[str]:
        """Extract on-demand requested file paths from `{"request_context": [...]}`."""
        text = raw_output.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return []
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, dict):
            return []
        req = parsed.get("request_context")
        if not isinstance(req, list):
            return []
        cleaned: list[str] = []
        for item in req:
            if isinstance(item, str) and item.strip():
                raw = item.strip()
                if raw.startswith("/") or ".." in Path(raw).parts:
                    continue
                rel = raw.removeprefix("./")
                if rel:
                    cleaned.append(rel)
        return cleaned

    def _safe_read_rel(self, repo_root: Path, rel: str, max_file_chars: int = 12_000) -> str | None:
        root = repo_root.resolve()
        candidate = (root / rel).resolve(strict=False)
        if not candidate.is_relative_to(root):
            return None
        if (
            sensitive_project_path(rel)
            or sensitive_project_path(candidate.relative_to(root))
            or not candidate.is_file()
        ):
            return None
        try:
            with candidate.open(encoding="utf-8", errors="replace") as source:
                raw = source.read(max_file_chars)
        except OSError:
            return None
        cleaned, _ = sanitize_untrusted_text(raw[:max_file_chars])
        return cleaned

    def _resolve_import_neighbors(
        self, repo_root: Path, seed_contents: list[tuple[str, str]]
    ) -> list[str]:
        """Find local repository files imported by seed files."""
        neighbors: list[str] = []
        seen: set[str] = set()
        src_prefix = "src/" if (repo_root / "src").is_dir() else ""

        for rel_path, content in seed_contents:
            parent_rel = Path(rel_path).parent
            # Python imports
            for m in _PY_IMPORT_RE.finditer(content):
                mod = (m.group(1) or m.group(2) or "").strip()
                if not mod:
                    continue
                mod_path = mod.replace(".", "/")
                for candidate_rel in (
                    f"{src_prefix}{mod_path}.py",
                    f"{src_prefix}{mod_path}/__init__.py",
                    f"{mod_path}.py",
                ):
                    if candidate_rel not in seen and (repo_root / candidate_rel).is_file():
                        seen.add(candidate_rel)
                        neighbors.append(candidate_rel)
            # TypeScript / JS relative imports
            for m in _TS_IMPORT_RE.finditer(content):
                imp = (m.group(1) or m.group(2) or "").strip()
                if not imp:
                    continue
                base = (parent_rel / imp).as_posix()
                # Normalize ./ and ../ safely via Path
                for ext in ("", ".ts", ".js", "/index.ts", "/index.js"):
                    probe = (repo_root / (base + ext)).resolve(strict=False)
                    if probe.is_relative_to(repo_root.resolve()) and probe.is_file():
                        rel_probe = probe.relative_to(repo_root.resolve()).as_posix()
                        if rel_probe not in seen:
                            seen.add(rel_probe)
                            neighbors.append(rel_probe)
        return neighbors

    def _recent_git_summary(self, repo_root: Path) -> str:
        if not (repo_root / ".git").exists():
            return ""
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-n", "4", "--oneline"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return ""
        return "Recent commits:\n" + proc.stdout.strip()

    def build_context(
        self,
        repo_root: Path,
        task: MissionTask,
        all_tasks: list[MissionTask],
        candidate: ProviderCandidate,
        *,
        extra_requested_paths: Sequence[str] = (),
        previous_error: str = "",
        failed_code: str = "",
    ) -> str:
        """Assemble prioritized, budgeted context for a task and model candidate."""
        root = Path(repo_root).resolve()
        repo_files = [
            p
            for p in root.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and ".venv" not in p.parts
            and "__pycache__" not in p.parts
        ]
        budget = self.compute_budget_chars(candidate, task, len(repo_files))

        task_map = {t.task_id: t for t in all_tasks}
        direct_deps: list[str] = []
        transitive_deps: list[str] = []
        visited_deps: set[str] = {task.task_id}
        queue: list[tuple[str, int]] = [(did, 1) for did in task.depends_on]
        while queue:
            did, depth = queue.pop(0)
            if did in visited_deps or did not in task_map:
                continue
            visited_deps.add(did)
            dep_task = task_map[did]
            if depth == 1:
                direct_deps.extend(dep_task.allowed_paths)
            else:
                transitive_deps.extend(dep_task.allowed_paths)
            for nxt in dep_task.depends_on:
                if nxt not in visited_deps:
                    queue.append((nxt, depth + 1))

        ordered_candidates: list[str] = []
        seen_order: set[str] = set()

        def _push(paths: Sequence[str]) -> None:
            for p in paths:
                if p and p not in seen_order:
                    seen_order.add(p)
                    ordered_candidates.append(p)

        # Priority 1: Target existing files (critical for bugfixes & refactors)
        _push(task.allowed_paths)
        # Priority 2: Project manifests
        _push([m for m in _MANIFEST_FILES if (root / m).is_file()])
        # Priority 3: Direct & 1-hop transitive dependency files
        _push(direct_deps)
        _push(transitive_deps)
        # Priority 4: Model-requested extra files
        _push(extra_requested_paths)

        loaded: list[tuple[str, str]] = []
        used_chars = 0
        per_file_cap = min(12_000, max(3_500, budget // 2))

        for rel in ordered_candidates:
            if used_chars >= budget:
                break
            content = self._safe_read_rel(root, rel, max_file_chars=per_file_cap)
            if content is None:
                continue
            remaining = budget - used_chars
            if len(content) > remaining and loaded:
                # Fit a truncated slice if some room remains
                if remaining > 400:
                    loaded.append((rel, content[: remaining - 20] + "\n... [truncated]"))
                    used_chars = budget
                break
            loaded.append((rel, content))
            used_chars += len(content)

        # Priority 5: Import/symbol neighbors of loaded files if budget remains
        if used_chars < budget - 300:
            neighbors = self._resolve_import_neighbors(root, loaded)
            for rel in neighbors:
                if rel in seen_order or used_chars >= budget - 200:
                    continue
                seen_order.add(rel)
                content = self._safe_read_rel(
                    root, rel, max_file_chars=min(6_000, budget - used_chars)
                )
                if content is None:
                    continue
                loaded.append((rel, content))
                used_chars += len(content)

        sections: list[str] = []
        if loaded:
            file_blocks = "\n".join(f"--- {rel} ---\n{txt}" for rel, txt in loaded)
            sections.append(f"Current files (budget={budget} chars):\n{file_blocks}")

        git_summary = self._recent_git_summary(root)
        if git_summary and used_chars + len(git_summary) < budget + 800:
            sections.append(git_summary)

        if previous_error:
            sections.append(f"Previous error:\n{previous_error[-1200:]}")
        if failed_code:
            sections.append(f"Previous attempt code:\n{failed_code[:2500]}")

        return "\n\n".join(sections)
