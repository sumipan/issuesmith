"""test_design_lint.py — DesignLintRules unit tests"""

from __future__ import annotations

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gate_rules import GATE_REGISTRY
from issuesmith.gate_rules.design_lint_rules import DesignLintRules
from tests import legacy_text


def test_youkakunin_returns_violation():
    rule_ids = {item[1] for item in DesignLintRules.FAIL_PATTERNS}
    assert "design_lint.forbidden_word.youkakunin" in rule_ids


def test_mitei_returns_violation():
    rule_ids = {item[1] for item in DesignLintRules.FAIL_PATTERNS}
    assert "design_lint.forbidden_word.mitei" in rule_ids


def test_kentouchuu_returns_violation():
    rule_ids = {item[1] for item in DesignLintRules.FAIL_PATTERNS}
    assert "design_lint.forbidden_word.kentouchuu" in rule_ids


def test_user_confirm_returns_violation():
    rule_ids = {item[1] for item in DesignLintRules.FAIL_PATTERNS}
    assert "design_lint.forbidden_word.user_confirm" in rule_ids


_VALID_YAML_HEAD = (
    '```yaml\n'
    'target_repo: sumipan/nexus\n'
    'base_branch: main\n'
    'allow_paths:\n'
    '  - "**"\n'
    '```\n\n'
)


def test_clean_body_returns_empty():
    # ASCII fixture data.
    violations = DesignLintRules().check(_VALID_YAML_HEAD + "## c6982_c8981\nc3053_c308C_c306F_c666E_c901A_c306E_Design_c66F8_c3067_c3059_c3002\n", [])
    assert violations == []


def test_code_block_excluded():
    # ASCII fixture data.
    body = "c901A_c5E38_c30C6_c30AD_c30B9_c30C8\n\n```python\n# TODO: remove\nFAIL_PATTERNS = []\n```\n"
    violations = DesignLintRules().check(body, [])
    assert not any(v.rule_id == "design_lint.forbidden_word.todo" for v in violations)


def test_inline_code_excluded():
    # ASCII fixture data.
    body = _VALID_YAML_HEAD + "Acceptance Criteria: `TODO:` c3092_c542B_c3080 body c306F FAIL"
    violations = DesignLintRules().check(body, [])
    assert violations == []


def test_cp1_must_fail_false_passes():
    # ASCII fixture data.
    body = "```yaml\ncp1_must_fail: false\n```\n\n## c6982_c8981\nc5185_c5BB9\n"
    violations = DesignLintRules().check(body, [])
    assert not any(v.rule_id == "design_lint.intentional_hold" for v in violations)


def test_miteigi_not_flagged():
    """The Japanese word for 'undefined' must not be false-positive-flagged as 'undecided'."""
    # ASCII fixture data.
    violations = DesignLintRules().check("c672A_c5B9A_c7FA9_c5909_c6570_c3092_c53C2_c7167_c3057_c3066_c3044_c307E_c3059", [])
    assert not any(v.rule_id == "design_lint.forbidden_word.mitei" for v in violations)


def test_labels_param_ignored():
    """labels parameter is accepted but does not affect behavior."""
    violations = DesignLintRules().check("TBD", ["some-label", "other-label"])
    assert any(v.rule_id == "design_lint.forbidden_word.tbd" for v in violations)


def test_gate_registry_registered():
    import issuesmith.gate_rules.design_lint_rules  # noqa: F401 — ensure module loaded
    assert GATE_REGISTRY.get("design_lint") is DesignLintRules


def test_fix_hint_present_for_forbidden_words():
    violations = DesignLintRules().check("TBD", [])
    v = next(v for v in violations if v.rule_id == "design_lint.forbidden_word.tbd")
    assert v.fix_hint is not None


# --- Issue #1774: yaml_contract violations are auto_fixable=True ---


def test_broken_yaml_block_is_missing_block():
    # ASCII fixture data.
    body = "```yaml\n: : broken [\n```\n\n## c6982_c8981\nc672C_c6587\n"
    violations = DesignLintRules().check(body, [])
    assert any(v.rule_id == "design_lint.yaml_contract.missing_block" for v in violations)


_CHANGE_TABLE_HEADER = (
    f"| {legacy_text.REPOSITORY} | {legacy_text.FILE_PATH} | "
    f"{legacy_text.CHANGE_TYPE} | {legacy_text.DESCRIPTION} |\n"
    "|---|---|---|---|\n"
)


@pytest.fixture
def _config_owner_a(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "owner-a/repo-a", "scope_gate": {"enabled": False}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield
    reset_config_cache()


def test_missing_target_repo_defaults_to_config_repo(_config_owner_a):
    """Refs #7156."""
    head = (
        "base_branch: main\n"
        "allow_paths:\n"
        '  - "tests/**"\n'
    )
    table = (
        "| `owner-a/repo-a` | `tests/a/test_x.py` | new | x |\n"
    )
    body = (
        f"```yaml\n{head}```\n\n## Changed Files\n\n"
        f"{_CHANGE_TABLE_HEADER}{table}"
    )
    all_v = DesignLintRules().check(body, [])
    missing = [
        v for v in all_v if v.rule_id == "design_lint.yaml_contract.missing_required"
    ]
    assert len(missing) == 1
    assert "<owner>/<repo>" in (missing[0].fix_hint or "")


