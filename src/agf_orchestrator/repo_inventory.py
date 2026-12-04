"""Full-repository inventory scanner and verifiable acceptance criteria extractor."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence

_SKIP_PARTS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".agf-worktrees",
        ".build",
        "dist",
        "build",
    }
)

_RELEVANT_SUFFIXES = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".swift",
        ".xml",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".md",
        ".sh",
    }
)


def scan_repository_inventory(repo_root: str | Path) -> dict[str, Any]:
    """Index all relevant source, test, config, and doc files in `repo_root`."""
    root = Path(repo_root).resolve()
    modules: dict[str, list[str]] = defaultdict(list)
    test_files: list[str] = []
    source_files: list[str] = []
    doc_files: list[str] = []
    config_files: list[str] = []

    if not root.is_dir():
        return {
            "repository": str(root),
            "total_relevant_files": 0,
            "modules": {},
            "source_files": [],
            "test_files": [],
            "doc_files": [],
            "config_files": [],
        }

    for directory, children, filenames in os.walk(root, followlinks=False):
        children[:] = sorted(
            name for name in children if name not in _SKIP_PARTS and not name.startswith(".")
        )
        for filename in sorted(filenames):
            p = Path(directory) / filename
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            parts = Path(rel).parts
            suf = p.suffix.lower()
            if suf not in _RELEVANT_SUFFIXES:
                continue
            top = parts[0] if len(parts) > 1 else "(root)"
            modules[top].append(rel)
            low = rel.lower()
            name_low = p.name.lower()
            if (
                "test" in low
                or name_low.startswith("test_")
                or name_low.endswith((".test.ts", ".test.js"))
            ):
                test_files.append(rel)
            elif suf == ".md":
                doc_files.append(rel)
            elif suf in {".json", ".toml", ".yaml", ".yml", ".xml"}:
                config_files.append(rel)
            else:
                source_files.append(rel)

    total = len(source_files) + len(test_files) + len(doc_files) + len(config_files)
    return {
        "repository": str(root),
        "total_relevant_files": total,
        "modules": {k: v for k, v in sorted(modules.items())},
        "source_files": source_files,
        "test_files": test_files,
        "doc_files": doc_files,
        "config_files": config_files,
    }


def extract_verifiable_criteria(
    objective: str,
    explicit: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Extract individual verifiable acceptance criteria while preserving the original objective."""
    items: list[str] = [str(c).strip() for c in explicit if str(c).strip()]

    if not items and objective:
        # Match actual section headings, not incidental mentions in prose.
        heading = re.compile(
            r"^(?:#{1,6}\s*)?(?:\d+[.)]\s+)?"
            r"(?:criterios(?: definitivos)? de (?:finalización|aceptación)"
            r"|acceptance criteria|completion criteria)\s*:?$",
            re.I,
        )
        lines = objective.splitlines()
        sections: list[list[str]] = []
        current: list[str] | None = None
        for raw in lines:
            line = raw.strip()
            if heading.fullmatch(line):
                current = []
                sections.append(current)
                continue
            if current is None or not line:
                continue
            item = re.match(r"^(?:\d+[.)]|[-*•])\s+(.+)$", line)
            if line.startswith("#") or (item and item.group(1).isupper()):
                current = None
                continue
            if item:
                current.append(item.group(1).strip())
            elif current:
                # The list ended; do not consume later sections or report bullets.
                current = None
        items = next((section for section in reversed(sections) if section), [])
        if not items:
            inline = re.search(
                r"(?im)^\s*(?:#{1,6}\s*)?"
                r"(?:acceptance criteria|criterios(?: de (?:finalización|aceptación))?)"
                r"\s*:[ \t]*(.+)$",
                objective,
            )
            numbered = re.split(r"(?:^|,\s*|;\s*|\s+)\d+[.)]\s+", inline.group(1)) if inline else []
            items = [item.strip(" ,;") for item in numbered if item.strip(" ,;")]
        if not items:
            items = [
                m.group(1).strip()
                for raw in lines
                if (m := re.match(r"^\s*(?:\d+[.)]|[-*•])\s+(.+)$", raw))
            ]

    if not items and objective.strip():
        # Split compound objective clauses into verifiable criteria without truncating meaning
        clauses = [
            c.strip() for c in re.split(r"(?:\.\s+|\n+|;\s+)", objective.strip()) if c.strip()
        ]
        items = clauses or [objective.strip()]

    seen: set[str] = set()
    criteria: list[dict[str, Any]] = []
    for desc in items:
        norm = desc.strip()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        criteria.append(
            {
                "criterion_id": f"c{len(criteria) + 1:02d}",
                "description": norm,
                "mandatory": True,
            }
        )
    return criteria
