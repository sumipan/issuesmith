"""B1 Issue size gate.

Judges an Issue's size from its own change table (no clone is read, unlike
``scope_breadth``): counted files, concerns (distinct parent directories of
counted files) and whether deletion and creation are mixed. An oversized Issue
fails with a fix_hint that explains splitting only when splitting is
configured; the gate never
rewrites the body itself.
"""

from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass

import yaml

from issuesmith.config import ScopeSizeConfig, get_config
from issuesmith.context_hook import parse_issue_metadata
from issuesmith.contract import extract_change_table_rows
from issuesmith.gate_registry import GATE_REGISTRY, Violation

logger = logging.getLogger(__name__)

_EXCLUDE_PREFIXES: tuple[str, ...] = (
    "tests/",
    "docs/",
    "README.md",
    "CHANGELOG.md",
    "pyproject.toml",
)


def is_atomic(body: str, cfg: ScopeSizeConfig | None = None) -> bool:
    """True when the Issue YAML declares ``split: atomic``."""
    try:
        metadata = parse_issue_metadata(body)
    except (ValueError, yaml.YAMLError):
        metadata = {}
    return metadata.get("split") == "atomic"


@dataclass(frozen=True)
class SizeMeasure:
    files: tuple[str, ...]                 # counted paths (table order)
    concerns: dict[str, tuple[str, ...]]   # parent dir -> paths (table order)
    kinds: frozenset[str]                  # subset of {"delete", "new", "modify"}


def _concern_display_name(concern: str) -> str:
    """Display name for a concern key; root-level files (key ``.``) show as ``root``."""
    return "root" if concern == "." else concern


def _is_counted(path: str) -> bool:
    """True when a change-table path counts toward scope_size file limits."""
    return not path.startswith(_EXCLUDE_PREFIXES)


def _normalize_kind(change_type: str, cfg: ScopeSizeConfig) -> str:
    """Map a change-table kind cell to ``delete`` / ``new`` / ``modify``.

    The kind vocabulary comes from ``scope_size.delete_words`` / ``new_words``
    (English defaults; hosts writing Issues in another language configure theirs).
    """
    lowered = change_type.lower()
    if any(word in lowered for word in cfg.delete_words):
        return "delete"
    if any(word in lowered for word in cfg.new_words):
        return "new"
    return "modify"


def _common_prefix(strings: list[str]) -> str:
    if not strings:
        return ""
    prefix = strings[0]
    for name in strings[1:]:
        limit = min(len(prefix), len(name))
        i = 0
        while i < limit and prefix[i] == name[i]:
            i += 1
        prefix = prefix[:i]
    return prefix


def _sibling_dirs_share_prefix(parent_dirs: tuple[str, ...]) -> bool:
    """True when sibling directory basenames share a hyphenated common prefix."""
    basenames = [posixpath.basename(parent) for parent in parent_dirs]
    if len(basenames) < 2:
        return False
    prefix = _common_prefix(basenames)
    return len(prefix) >= 2 and prefix.endswith("-")


def _group_paths_by_concern(paths: tuple[str, ...] | list[str]) -> dict[str, tuple[str, ...]]:
    """Map concern directory keys to counted file paths (table order preserved)."""
    parent_to_paths: dict[str, list[str]] = {}
    for path in paths:
        if "/" not in path:
            continue
        parent = posixpath.dirname(path) or "."
        parent_to_paths.setdefault(parent, []).append(path)

    concerns: dict[str, list[str]] = {}
    singleton_parents: dict[str, list[str]] = {}
    for parent, grouped in parent_to_paths.items():
        if len(grouped) >= 2:
            concerns[parent] = grouped
        else:
            singleton_parents[parent] = grouped

    by_grandparent: dict[str, list[str]] = {}
    for parent in singleton_parents:
        grandparent = posixpath.dirname(parent) or "."
        by_grandparent.setdefault(grandparent, []).append(parent)

    for grandparent, parents in by_grandparent.items():
        parent_tuple = tuple(parents)
        if len(parents) >= 2 and _sibling_dirs_share_prefix(parent_tuple):
            merged: list[str] = []
            for parent in parents:
                merged.extend(singleton_parents[parent])
            concerns[grandparent] = concerns.get(grandparent, []) + merged
        else:
            for parent in parents:
                concerns[parent] = singleton_parents[parent]

    return {key: tuple(value) for key, value in concerns.items()}


def _counted_rows(body: str, cfg: ScopeSizeConfig) -> list[tuple[str, str]]:
    """Return ``(path, kind)`` for counted rows, deduplicated by ``(repo, path)``."""
    seen: set[tuple[str, str]] = set()
    rows: list[tuple[str, str]] = []
    for repo, path, change_type in extract_change_table_rows(body):
        if (repo, path) in seen:
            continue
        seen.add((repo, path))
        if not _is_counted(path):
            continue
        rows.append((path, _normalize_kind(change_type, cfg)))
    return rows


def measure_size(body: str, cfg: ScopeSizeConfig | None = None) -> SizeMeasure:
    cfg = cfg or get_config().scope_size
    rows = _counted_rows(body, cfg)
    paths = [path for path, _ in rows]
    return SizeMeasure(
        files=tuple(paths),
        concerns=_group_paths_by_concern(paths),
        kinds=frozenset(kind for _, kind in rows),
    )


def _fix_hint(cfg: ScopeSizeConfig) -> str:
    hard_max = get_config().scope_gate.hard_max_files
    atomic_line = (
        "If the change must land as one PR (e.g. a file move plus reader updates "
        "where no intermediate state is valid), add `split: atomic` to the "
        f"leading yaml block. allow_paths entries are capped at "
        f"scope_gate.hard_max_files ({hard_max})."
    )
    if not get_config().milestone_label:
        return "\n".join(
            [
                atomic_line,
                "Splitting is not enabled for this line, so this Issue cannot be split "
                "into child Issues. If the change is still too large, make the request "
                f"smaller (at or below scope_size.max_files ({cfg.max_files}) counted "
                "files) and file it again.",
            ]
        )
    sections = get_config().sections
    sub_prefix = get_config().language.sub_header_prefix
    milestone_name = sections["milestone"]
    plan_name = sections["sub_plan"]
    return "\n".join(
        [
            atomic_line,
            "For splittable changes, split by stages where intermediate states "
            f"remain valid (for example: create, then rewire callers, then delete). "
            f"Add `## {milestone_name}` > `### {plan_name}`, "
            f"`#### {sub_prefix}N: <title>` sub blocks under "
            f"`## {sections['design']}`, add the milestone label"
            f" (`{get_config().milestone_label}`), and keep each "
            f"sub's counted files at or below scope_size.max_files ({cfg.max_files}). "
            "Plan dependencies must reference only earlier rows. Do not split "
            "mechanically by directory.",
            "Keep file moves (deleting one path and creating the same content "
            "elsewhere) within a single sub.",
        ]
    )


class ScopeSizeRules:
    def check(self, body: str, labels: list[str]) -> list[Violation]:
        if get_config().is_milestone(labels):
            return []
        cfg = get_config().scope_size
        if is_atomic(body, cfg):
            return []
        if not extract_change_table_rows(body):
            return []

        rows = _counted_rows(body, cfg)
        measure = measure_size(body, cfg)
        fix_hint = _fix_hint(cfg)

        def _violation(rule_id: str, message: str) -> Violation:
            return Violation(
                rule_id=rule_id,
                severity="fail",
                message=message,
                location=None,
                auto_fixable=False,
                fix_hint=fix_hint,
            )

        violations: list[Violation] = []
        if len(measure.files) > cfg.max_files:
            violations.append(
                _violation(
                    "scope_size.too_many_files",
                    f"Issue changes too many files: files={len(measure.files)}/{cfg.max_files}",
                )
            )
        if len(measure.concerns) > cfg.max_concerns:
            dirs = ", ".join(_concern_display_name(c) for c in measure.concerns)
            violations.append(
                _violation(
                    "scope_size.too_many_concerns",
                    "Issue spans too many concerns: "
                    f"concerns={len(measure.concerns)}/{cfg.max_concerns} ({dirs})",
                )
            )
        if {"delete", "new"} <= measure.kinds:
            deleted = ", ".join(p for p, k in rows if k == "delete")
            created = ", ".join(p for p, k in rows if k == "new")
            violations.append(
                _violation(
                    "scope_size.delete_with_new",
                    f"Issue mixes deletion and creation: delete=[{deleted}] new=[{created}]",
                )
            )
        return violations


GATE_REGISTRY["scope_size"] = ScopeSizeRules
