from __future__ import annotations

import re

import yaml

from issuesmith.config import get_config
from issuesmith.context_hook import parse_issue_metadata, validate_issue_metadata
from issuesmith.contract import AC_CHECKBOX_RE, extract_change_table_rows
from issuesmith.gate_registry import GATE_REGISTRY, Violation
from issuesmith.gate_rules.ac_format_rules import extract_yaml_block, get_ac_section
from issuesmith.gate_rules.common import strip_code_regions
from issuesmith.gate_rules.milestone_subdesign_rules import extract_sub_blocks

_YAML_CONTRACT_FIXES: dict[str, tuple[bool, str]] = {
    "missing_required": (
        True,
        "add `target_repo: <owner>/<repo>` (the repository the change lands in)"
        " to the leading YAML block",
    ),
    "annotation_in_path": (
        True,
        "remove parenthesized notes (`(...)`) from allow_paths and list file paths only",
    ),
    "invalid_path_format": (
        True,
        "remove paths starting with `/var/tmp/` from allow_paths",
    ),
}
_YAML_CONTRACT_DEFAULT_FIX = (False, "set target_repo to the matching repository")
# Parent ACs about the milestone process itself (not covered by any sub AC).
_META_AC_PATTERN = re.compile(
    r"(PR\s*#\d+"
    r"|child\s+issues?\s+(?:are\s+)?(?:created|filed)"
    r"|close\s+this\s+issue"
    r"|all\s+sub-?issues?\s+(?:are\s+)?implemented)",
    re.IGNORECASE,
)
_OPTIONAL_AC_PATTERN = re.compile(r"^\(optional\)", re.IGNORECASE)
# Token separators: whitespace, ``:()/`` and these inclusive code point ranges (CJK
# symbols / punctuation, katakana middle dot, fullwidth punctuation).
_KEYWORD_SEP_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x30FB, 0x30FB),
    (0xFF01, 0xFF0F),
    (0xFF1A, 0xFF20),
)
_VERSION_ASSIGN_LINE = re.compile(r"^\s*version\s*=")


def check_version_line_in_diff(diff: str) -> list[Violation]:
    """Reject an LLM unified diff that changes pyproject.toml ``version =`` (#2766).

    ``scripts/issuesmith-version-bump.py`` bumps the version deterministically, so the
    path for the implementing LLM to rewrite the version line is closed structurally.
    """
    in_pyproject = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_pyproject = bool(re.search(r"[ab]/(?:.+/)?pyproject\.toml\b", line))
            continue
        if line.startswith("+++ b/"):
            in_pyproject = line[6:].rstrip().endswith("pyproject.toml")
            continue
        if not in_pyproject:
            continue
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if line[:1] not in "+-":
            continue
        if _VERSION_ASSIGN_LINE.match(line[1:]):
            return [
                Violation(
                    rule_id="design_lint.version_line_in_diff",
                    severity="fail",
                    message=(
                        "the LLM diff changes the pyproject.toml version = line;"
                        " issuesmith-version-bump.py bumps the version deterministically"
                    ),
                    location="pyproject.toml",
                    auto_fixable=False,
                    fix_hint=(
                        "drop the version = line change from the diff;"
                        " the publish step applies the bump automatically"
                    ),
                )
            ]
    return []


def _yaml_contract_fix(code: str) -> tuple[bool, str]:
    return _YAML_CONTRACT_FIXES.get(code, _YAML_CONTRACT_DEFAULT_FIX)


def _check_scope_gate_hard_max(metadata: dict) -> list[Violation]:
    """Reject Issue YAML scope_gate.max_files above config hard_max_files (#3349)."""
    raw = metadata.get("scope_gate")
    if not isinstance(raw, dict) or "max_files" not in raw:
        return []
    try:
        max_files = int(raw["max_files"])
    except (TypeError, ValueError):
        return [
            Violation(
                rule_id="design_lint.yaml_contract.scope_gate_over_hard_max",
                severity="fail",
                message="scope_gate.max_files is not an integer",
                location="scope_gate.max_files",
                auto_fixable=True,
                fix_hint=(
                    "set scope_gate.max_files to an integer <= "
                    f"{get_config().scope_gate.hard_max_files}"
                ),
            )
        ]
    hard = get_config().scope_gate.hard_max_files
    if max_files <= hard:
        return []
    return [
        Violation(
            rule_id="design_lint.yaml_contract.scope_gate_over_hard_max",
            severity="fail",
            message=(
                f"scope_gate.max_files ({max_files}) exceeds "
                f"hard_max_files ({hard})"
            ),
            location="scope_gate.max_files",
            auto_fixable=True,
            fix_hint=f"set scope_gate.max_files to {hard} or less",
        )
    ]


def _allow_paths_count(metadata: dict) -> int:
    allow_paths_raw = metadata.get("allow_paths", [])
    if isinstance(allow_paths_raw, str):
        return 1
    if isinstance(allow_paths_raw, list):
        return len(allow_paths_raw)
    return 0


def _check_split(metadata: dict) -> list[Violation]:
    if "split" not in metadata:
        return []
    split = metadata.get("split")
    if split == "atomic":
        hard = get_config().scope_gate.hard_max_files
        count = _allow_paths_count(metadata)
        if count > hard:
            return [
                Violation(
                    rule_id="design_lint.yaml_contract.split_atomic_over_hard_max",
                    severity="fail",
                    message=(
                        f"split: atomic Issues are limited to {hard} allow_paths "
                        f"entries (got {count})"
                    ),
                    location="allow_paths",
                    auto_fixable=False,
                    fix_hint=(
                        "split the Issue; atomic Issues are limited to "
                        "hard_max_files allow_paths entries"
                    ),
                )
            ]
        return []
    return [
        Violation(
            rule_id="design_lint.yaml_contract.split_invalid",
            severity="fail",
            message=f"split must be atomic (got {split!r})",
            location="split",
            auto_fixable=False,
            fix_hint="set split to atomic or remove it",
        )
    ]


def _extract_sub_ac_section(block: str) -> str | None:
    ac = get_config().sections["acceptance_criteria"]
    match = re.search(
        rf"\*\*{re.escape(ac)}\*\*:?\s*\n(.*?)(?=\*\*|\Z)",
        block,
        re.DOTALL,
    )
    return match.group(1) if match else None


def _extract_ac_checkbox_items(section: str) -> list[str]:
    items: list[str] = []
    for line in section.splitlines():
        m = AC_CHECKBOX_RE.match(line)
        if m and line[m.end() :][:1].isspace():
            items.append(line[m.end() :].strip())
    return items


def _sub_location(sub_num: int) -> str:
    return f"#### {get_config().language.sub_header_prefix}{sub_num}"


def _is_new_or_modify(change_type: str) -> bool:
    """True for a non-empty change-type cell that is not a delete word of the pack."""
    lowered = change_type.strip().lower()
    if not lowered:
        return False
    return not any(w.lower() in lowered for w in get_config().language.delete_words)


def _is_keyword_sep(ch: str) -> bool:
    return ch.isspace() or ch in ":()/" or any(lo <= ord(ch) <= hi for lo, hi in _KEYWORD_SEP_RANGES)


def _keyword_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    current: list[str] = []
    for ch in text.strip():
        if _is_keyword_sep(ch):
            tokens.append("".join(current))
            current = []
        else:
            current.append(ch)
    tokens.append("".join(current))
    return [t for t in tokens if len(t) >= 3]


_CONCRETE_HINT = "replace it with a concrete description"


class DesignLintRules:
    # (pattern, rule_id, message, fix_hint). Rule ids keep their historical names.
    FAIL_PATTERNS: list[tuple[str, str, str, str]] = [
        (r"TODO:", "design_lint.forbidden_word.todo", "TODO: remains", _CONCRETE_HINT),
        (r"TBD", "design_lint.forbidden_word.tbd", "TBD remains", _CONCRETE_HINT),
        (
            r"(?i)\b(?:needs confirmation|to be confirmed)\b",
            "design_lint.forbidden_word.youkakunin",
            '"needs confirmation" remains',
            _CONCRETE_HINT,
        ),
        (r"(?i)\bundecided\b", "design_lint.forbidden_word.mitei", '"undecided" remains', _CONCRETE_HINT),
        (
            r"(?i)\bunder consideration\b",
            "design_lint.forbidden_word.kentouchuu",
            '"under consideration" remains',
            _CONCRETE_HINT,
        ),
        (
            r"(?i)\b(?:confirm|check) with the user\b",
            "design_lint.forbidden_word.user_confirm",
            '"confirm with the user" remains',
            _CONCRETE_HINT,
        ),
    ]

    def _parse_must_fail(self, body: str) -> bool:
        match = re.match(r"^```yaml\s*\n([\s\S]*?)```", body.lstrip())
        if not match:
            return False
        frontmatter = match.group(1)
        return bool(re.search(r"^\s*cp1_must_fail\s*:\s*true\s*$", frontmatter, re.MULTILINE))

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        violations: list[Violation] = []
        stripped = strip_code_regions(body)

        for pattern, rule_id, message, fix_hint in self.FAIL_PATTERNS:
            if re.search(pattern, stripped):
                violations.append(Violation(
                    rule_id=rule_id,
                    severity="fail",
                    message=message,
                    location=None,
                    auto_fixable=True,
                    fix_hint=fix_hint,
                ))

        if self._parse_must_fail(body):
            violations.append(Violation(
                rule_id="design_lint.intentional_hold",
                severity="fail",
                message="cp1_must_fail: true is set",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            ))

        # YAML contract check. A missing or unparsable leading block fails as missing_block.
        # Skipping it would let a "draft-done without YAML" through until P0 at the
        # develop entrance stops it (#2539/#2541).
        try:
            metadata = parse_issue_metadata(body)
        except (ValueError, yaml.YAMLError) as exc:
            fence_hint = (
                "the body starts with `---`; a `--- ... ---` block is not read as metadata. "
                if body.lstrip().startswith("---")
                else ""
            )
            violations.append(Violation(
                rule_id="design_lint.yaml_contract.missing_block",
                severity="fail",
                message=f"the leading yaml metadata block is missing or unparsable: {exc}",
                location=None,
                auto_fixable=True,
                fix_hint=fence_hint + (
                    "add a yaml block of this form at the top of the Issue body"
                    f" (derive allow_paths from the \"{get_config().sections['changed_files']}\""
                    " table; name target_repo when the target is an external repository):\n"
                    "```yaml\n"
                    "base_branch: main\n"
                    "allow_paths:\n"
                    "  - \"<changed path pattern>\"\n"
                    "```"
                ),
            ))
        else:
            for mv in validate_issue_metadata(metadata):
                auto_fixable, fix_hint = _yaml_contract_fix(mv.code)
                violations.append(Violation(
                    rule_id=f"design_lint.yaml_contract.{mv.code}",
                    severity="fail",
                    message=mv.message,
                    location=mv.field,
                    auto_fixable=auto_fixable,
                    fix_hint=fix_hint,
                ))
            violations.extend(_check_scope_gate_hard_max(metadata))
            violations.extend(_check_split(metadata))

        if get_config().is_milestone(labels):
            violations.append(Violation(
                rule_id="design_lint.intentional_hold",
                severity="fail",
                message="milestone scope label is set (design lint always fails)",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            ))
            violations.extend(self._check_milestone_sub_blocks(body))
            violations.extend(self._check_milestone_sub_ac_yaml(body))
            violations.extend(self._check_parent_ac_orphans(body))
            violations.extend(self._check_paths_must_exist_design(body))

        return violations

    def _check_milestone_sub_blocks(self, body: str) -> list[Violation]:
        violations: list[Violation] = []
        for sub_num, block in extract_sub_blocks(body):
            stripped = strip_code_regions(block)
            for pattern, rule_id, message, fix_hint in self.FAIL_PATTERNS:
                if re.search(pattern, stripped):
                    violations.append(Violation(
                        rule_id=f"{rule_id}.sub{sub_num}",
                        severity="fail",
                        message=f"Sub {sub_num}: {message}",
                        location=_sub_location(sub_num),
                        auto_fixable=True,
                        fix_hint=fix_hint,
                    ))
        return violations

    def _check_milestone_sub_ac_yaml(self, body: str) -> list[Violation]:
        violations: list[Violation] = []
        ac = get_config().sections["acceptance_criteria"]
        for sub_num, block in extract_sub_blocks(body):
            ac_section = _extract_sub_ac_section(block)
            if ac_section is None:
                violations.append(Violation(
                    rule_id="design_lint.milestone.sub_ac_yaml_missing",
                    severity="fail",
                    message=f"Sub {sub_num}: no {ac} section",
                    location=_sub_location(sub_num),
                    auto_fixable=False,
                    fix_hint=None,
                ))
                continue
            if extract_yaml_block(ac_section) is None:
                violations.append(Violation(
                    rule_id="design_lint.milestone.sub_ac_yaml_missing",
                    severity="fail",
                    message=f"Sub {sub_num}: {ac} has no ```yaml block",
                    location=_sub_location(sub_num),
                    auto_fixable=True,
                    fix_hint=f"add a paths_must_exist YAML block at the top of {ac}",
                ))
        return violations

    def _check_parent_ac_orphans(self, body: str) -> list[Violation]:
        if not extract_sub_blocks(body):
            return []
        ac_section = get_ac_section(body)
        if ac_section is None:
            return []
        parent_items = _extract_ac_checkbox_items(ac_section)
        sub_items: list[str] = []
        for _, block in extract_sub_blocks(body):
            sub_ac = _extract_sub_ac_section(block)
            if sub_ac:
                sub_items.extend(_extract_ac_checkbox_items(sub_ac))

        violations: list[Violation] = []
        ac_heading = get_config().sections["acceptance_criteria"]
        for item in parent_items:
            if _META_AC_PATTERN.search(item):
                continue
            if _OPTIONAL_AC_PATTERN.search(item):
                continue
            tokens = _keyword_tokens(item)
            if not tokens:
                continue
            covered = any(
                any(token in sub_item for token in tokens)
                for sub_item in sub_items
            )
            if not covered:
                violations.append(Violation(
                    rule_id="design_lint.milestone.parent_ac_orphan",
                    severity="fail",
                    message=f"parent AC is not covered by any sub AC: {item[:80]}",
                    location=f"## {ac_heading}",
                    auto_fixable=False,
                    fix_hint=None,
                ))
        return violations

    def _check_paths_must_exist_design(self, body: str) -> list[Violation]:
        if not extract_sub_blocks(body):
            return []
        ac_section = get_ac_section(body)
        if ac_section is None:
            return []
        yaml_text = extract_yaml_block(ac_section)
        if yaml_text is None:
            return []
        try:
            data = yaml.safe_load(yaml_text)
        except yaml.YAMLError:
            return []
        if not isinstance(data, dict):
            return []

        paths_must_exist = data.get("paths_must_exist", [])
        if not isinstance(paths_must_exist, list):
            return []

        mapped_paths: set[str] = set()
        for _, block in extract_sub_blocks(body):
            for _, path, change_type in extract_change_table_rows(block):
                if _is_new_or_modify(change_type):
                    mapped_paths.add(path)

        violations: list[Violation] = []
        ac_heading = get_config().sections["acceptance_criteria"]
        for path in paths_must_exist:
            if not isinstance(path, str):
                continue
            normalized = path.strip().strip("`")
            if normalized not in mapped_paths:
                violations.append(Violation(
                    rule_id="design_lint.milestone.paths_must_exist_unmapped",
                    severity="fail",
                    message=(
                        f"paths_must_exist `{normalized}` is not listed in"
                        " any sub's new or modify change-table row"
                    ),
                    location=f"## {ac_heading}",
                    auto_fixable=False,
                    fix_hint=None,
                ))
        return violations


GATE_REGISTRY["design_lint"] = DesignLintRules
