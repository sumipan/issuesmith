from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import yaml

from issuesmith.ac_contract import (
    GrepError,
    grep_matches,
    is_invalid_contract_path,
    normalize_grep_entry,
    normalize_reference_entry,
)
from issuesmith.config import get_config
from issuesmith.context_hook import parse_issue_metadata
from issuesmith.gate_registry import GATE_REGISTRY, Violation
from issuesmith.scope_gate import resolve_scope_root

_SCOPE_MILESTONE = "scope:" + "milestone"
_SCOPE_MIGRATION = "scope:" + "migration"

_ALLOWED_KEYS = frozenset({
    "paths_must_exist",
    "paths_must_not_exist",
    "references_must_resolve",
    "greps_must_be_empty",
    # scope:migration contract keys (required by migration_plan_rules, read by ac_contract / ac_complete_entry)
    "post_merge",
    "removed_trees",
})


def _allow_path_matches(path: str, allow_paths: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pat) for pat in allow_paths)


def check_greps_against_base(
    entries: list[dict],
    root: Path,
    ref: str,
    allow_paths: list[str],
) -> list[Violation]:
    """Flag grep hits on ``ref`` that fall outside ``allow_paths``."""
    violations: list[Violation] = []
    for i, entry in enumerate(entries):
        try:
            hits = grep_matches(root, entry, ref=ref)
        except GrepError as exc:
            violations.append(
                Violation(
                    rule_id="ac_format.grep_outside_allow_paths",
                    severity="fail",
                    message=f"greps_must_be_empty[{i}]: git grep failed: {exc}",
                    location=f"greps_must_be_empty[{i}]",
                    auto_fixable=False,
                    fix_hint=(
                        "Narrow greps_must_be_empty paths, add exclude entries, "
                        "or extend allow_paths for intentional matches."
                    ),
                )
            )
            continue
        for rel_path in hits:
            if _allow_path_matches(rel_path, allow_paths):
                continue
            violations.append(
                Violation(
                    rule_id="ac_format.grep_outside_allow_paths",
                    severity="fail",
                    message=(
                        f"greps_must_be_empty[{i}] matches {rel_path} on {ref}, "
                        "which is outside allow_paths"
                    ),
                    location=rel_path,
                    auto_fixable=False,
                    fix_hint=(
                        "Add the file to allow_paths, add it to exclude, or "
                        "narrow greps_must_be_empty paths."
                    ),
                )
            )
    return violations


def get_ac_section(body: str) -> str | None:
    heading = get_config().sections["acceptance_criteria"]
    match = re.search(
        rf"^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##|\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    return match.group(1) if match else None


def extract_yaml_block(section: str) -> str | None:
    match = re.search(r"^```yaml\n(.*?)\n```", section, re.DOTALL | re.MULTILINE)
    return match.group(1) if match else None


def _extract_new_file_paths_from_design(body: str) -> list[str]:
    """Return the paths of "new" rows in the change table inside the design section.

    The change-type cell (the cell right after the backticked path) is matched
    case-insensitively against the configured ``new_words`` vocabulary.
    """
    design = get_config().sections["design"]
    match = re.search(
        rf"^##\s+{re.escape(design)}\s*\n(.*?)(?=^##[^#]|\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    if not match:
        return []
    design_section = match.group(1)
    new_words = get_config().scope_size.new_words
    paths: list[str] = []
    for line in design_section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for i, cell in enumerate(cells[:-1]):
            path_match = re.fullmatch(r"`([^`]+\.[a-z]+)`", cell)
            if path_match is None:
                continue
            kind = cells[i + 1].lower()
            if any(word in kind for word in new_words):
                paths.append(path_match.group(1))
            break
    return paths


class AcFormatRules:
    def check(self, body: str, labels: list[str]) -> list[Violation]:
        is_structured = _SCOPE_MILESTONE in labels or _SCOPE_MIGRATION in labels
        ac_heading = get_config().sections["acceptance_criteria"]
        section = get_ac_section(body)

        if is_structured:
            if section is None:
                return [Violation(
                    rule_id="ac_format.section_missing",
                    severity="fail",
                    message=f"## {ac_heading} section is missing",
                    location=None,
                    auto_fixable=False,
                    fix_hint=None,
                )]
            yaml_text = extract_yaml_block(section)
            if yaml_text is None:
                new_paths = _extract_new_file_paths_from_design(body)
                if new_paths:
                    hint_lines = ["```yaml", "paths_must_exist:"]
                    hint_lines.extend(f"  - {p}" for p in new_paths)
                    hint_lines.append("```")
                    fix_hint = "\n".join(hint_lines)
                else:
                    changed = get_config().sections["changed_files"]
                    fix_hint = f"Derive paths_must_exist from the {changed} table"
                return [Violation(
                    rule_id="ac_format.yaml_block_missing",
                    severity="fail",
                    message=f"## {ac_heading} section is missing a ```yaml block",
                    location=None,
                    auto_fixable=True,
                    fix_hint=fix_hint,
                )]
        else:
            if section is None:
                return []
            yaml_text = extract_yaml_block(section)
            if yaml_text is None:
                return []

        try:
            data = yaml.safe_load(yaml_text)
        except yaml.YAMLError:
            return [Violation(
                rule_id="ac_format.yaml_invalid",
                severity="fail",
                message="failed to parse the YAML block",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        if not isinstance(data, dict):
            return [Violation(
                rule_id="ac_format.yaml_invalid",
                severity="fail",
                message="the YAML block must be a mapping",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        unknown_keys = set(data.keys()) - _ALLOWED_KEYS
        if unknown_keys:
            return [Violation(
                rule_id="ac_format.yaml_invalid",
                severity="fail",
                message=f"the YAML block contains disallowed keys: {sorted(unknown_keys)}",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        violations: list[Violation] = []
        for key in ("paths_must_exist", "paths_must_not_exist"):
            if key not in data:
                continue
            entries = data[key]
            if not isinstance(entries, list):
                violations.append(Violation(
                    rule_id="ac_format.path_entry_invalid",
                    severity="fail",
                    message=f"{key} must be a list",
                    location=key,
                    auto_fixable=False,
                    fix_hint=None,
                ))
                continue
            for i, entry in enumerate(entries):
                if is_invalid_contract_path(entry):
                    violations.append(Violation(
                        rule_id="ac_format.path_entry_invalid",
                        severity="fail",
                        message=(
                            f"{key}[{i}] must be a non-empty relative path"
                            f" without '..': {entry!r}"
                        ),
                        location=f"{key}[{i}]",
                        auto_fixable=False,
                        fix_hint=None,
                    ))

        refs = data.get("references_must_resolve")
        if refs is not None:
            if not isinstance(refs, list):
                violations.append(Violation(
                    rule_id="ac_format.reference_entry_invalid",
                    severity="fail",
                    message="references_must_resolve must be a list",
                    location="references_must_resolve",
                    auto_fixable=False,
                    fix_hint=None,
                ))
            else:
                _SYMBOL_HINT = (
                    "`path::symbol` is not supported. "
                    "Use a file path or `{file, key_path}` only; "
                    "verify symbol existence via checked AC and tests."
                )
                _NOT_A_PATH_HINT = (
                    "Write only a single relative source file path (or `{file, key_path}`). "
                    "Link or reference relations such as `A -> B` cannot be expressed in the "
                    "contract; list the source file only and verify the link via checked AC "
                    "and tests."
                )
                for i, entry in enumerate(refs):
                    _, _, error_kind = normalize_reference_entry(entry)
                    if error_kind == "symbol_form":
                        violations.append(Violation(
                            rule_id="ac_format.reference_symbol_form",
                            severity="fail",
                            message=f"references_must_resolve[{i}] contains a `path::symbol` form",
                            location=f"references_must_resolve[{i}]",
                            auto_fixable=True,
                            fix_hint=_SYMBOL_HINT,
                        ))
                    elif error_kind == "not_a_path":
                        violations.append(Violation(
                            rule_id="ac_format.reference_entry_invalid",
                            severity="fail",
                            message=f"references_must_resolve[{i}] is not a file path",
                            location=f"references_must_resolve[{i}]",
                            auto_fixable=True,
                            fix_hint=_NOT_A_PATH_HINT,
                        ))
                    elif error_kind is not None:
                        violations.append(Violation(
                            rule_id="ac_format.reference_entry_invalid",
                            severity="fail",
                            message=(
                                f"references_must_resolve[{i}] has an invalid form"
                                " (str or {{file, key_path}} required)"
                            ),
                            location=f"references_must_resolve[{i}]",
                            auto_fixable=False,
                            fix_hint=None,
                        ))

        grep_raw = data.get("greps_must_be_empty")
        valid_grep_entries: list[dict] = []
        if grep_raw is not None:
            if not isinstance(grep_raw, list):
                violations.append(
                    Violation(
                        rule_id="ac_format.grep_entry_invalid",
                        severity="fail",
                        message="greps_must_be_empty must be a list",
                        location="greps_must_be_empty",
                        auto_fixable=False,
                        fix_hint=None,
                    )
                )
            else:
                for i, entry in enumerate(grep_raw):
                    normalized, err = normalize_grep_entry(entry)
                    if err is not None:
                        violations.append(
                            Violation(
                                rule_id="ac_format.grep_entry_invalid",
                                severity="fail",
                                message=f"greps_must_be_empty[{i}]: {err}",
                                location=f"greps_must_be_empty[{i}]",
                                auto_fixable=False,
                                fix_hint=None,
                            )
                        )
                    else:
                        assert normalized is not None
                        valid_grep_entries.append(normalized)

        if valid_grep_entries:
            try:
                metadata = parse_issue_metadata(body)
            except ValueError:
                metadata = {}
            scope_root = resolve_scope_root(metadata, get_config())
            if scope_root is not None:
                allow_paths_raw = metadata.get("allow_paths", [])
                if isinstance(allow_paths_raw, str):
                    allow_paths = [allow_paths_raw]
                elif isinstance(allow_paths_raw, list):
                    allow_paths = [str(p) for p in allow_paths_raw]
                else:
                    allow_paths = []
                base_branch = str(metadata.get("base_branch") or "main")
                violations.extend(
                    check_greps_against_base(
                        valid_grep_entries,
                        scope_root,
                        f"origin/{base_branch}",
                        allow_paths,
                    )
                )
        return violations


GATE_REGISTRY["ac_format"] = AcFormatRules
