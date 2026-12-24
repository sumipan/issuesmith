"""Scope size gate fix_hint when splitting is configured or not."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, load_config, reset_config_cache
from issuesmith.gate_rules.scope_size import ScopeSizeRules

BUNDLED = Path("src/issuesmith/lines/develop/files/issuesmith.yaml")


@pytest.fixture
def reset_config(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_config_cache()
    yield
    reset_config_cache()


def _write_config_without_splitting(pytestconfig: pytest.Config, tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    base.pop("milestone_label", None)
    base.pop("milestone_chain", None)
    for ph in base["phases"]:
        if ph.get("name") == "split":
            ph["preconditions"] = ["design-done"]
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(base))
    return path


def _write_bundled_config(pytestconfig: pytest.Config, tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "issuesmith.yaml"
    path.write_text((pytestconfig.rootpath / BUNDLED).read_text())
    return path


def _oversized_body(repo: str, file_count: int) -> str:
    rows = "\n".join(
        f"| {repo} | src/pkg/f{i}.py | modify | change {i} |"
        for i in range(file_count)
    )
    return f"""```yaml
repo: {repo}
```

## Changed Files

| Repository | File path | Change type | Description |
|---|---|---|---|
{rows}
"""


def _enabled_split_hint() -> str:
    """Build the enabled-branch hint from the pre-change template and loaded config."""
    cfg = get_config()
    sections = cfg.sections
    hard_max = cfg.scope_gate.hard_max_files
    sub_prefix = cfg.language.sub_header_prefix
    milestone_name = sections["milestone"]
    plan_name = sections["sub_plan"]
    max_files = cfg.scope_size.max_files
    milestone_label = cfg.milestone_label
    return "\n".join(
        [
            "If the change must land as one PR (e.g. a file move plus reader updates "
            "where no intermediate state is valid), add `split: atomic` to the "
            f"leading yaml block. allow_paths entries are capped at "
            f"scope_gate.hard_max_files ({hard_max}).",
            "For splittable changes, split by stages where intermediate states "
            f"remain valid (for example: create, then rewire callers, then delete). "
            f"Add `## {milestone_name}` > `### {plan_name}`, "
            f"`#### {sub_prefix}N: <title>` sub blocks under "
            f"`## {sections['design']}`, add the milestone label"
            f" (`{milestone_label}`), and keep each "
            f"sub's counted files at or below scope_size.max_files ({max_files}). "
            "Plan dependencies must reference only earlier rows. Do not split "
            "mechanically by directory.",
            "Keep file moves (deleting one path and creating the same content "
            "elsewhere) within a single sub.",
        ]
    )


def test_fix_hint_without_splitting(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_config: None,
) -> None:
    cfg_path = _write_config_without_splitting(pytestconfig, tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    load_config(cfg_path)

    cfg = get_config()
    body = _oversized_body(cfg.repo, cfg.scope_size.max_files + 2)
    violations = ScopeSizeRules().check(body, [])

    assert violations
    milestone_section = cfg.sections["milestone"]
    plan_section = cfg.sections["sub_plan"]
    for v in violations:
        assert "split: atomic" in v.fix_hint
        assert "hard_max_files" in v.fix_hint
        assert milestone_section not in v.fix_hint
        assert plan_section not in v.fix_hint
        assert "milestone" not in v.fix_hint.lower()
        assert "smaller" in v.fix_hint
        assert "file it again" in v.fix_hint


def test_fix_hint_with_splitting_enabled(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_config: None,
) -> None:
    cfg_path = _write_bundled_config(pytestconfig, tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    load_config(cfg_path)

    cfg = get_config()
    body = _oversized_body(cfg.repo, cfg.scope_size.max_files + 2)
    expected_hint = _enabled_split_hint()
    violations = ScopeSizeRules().check(body, [])

    assert violations
    for v in violations:
        assert v.fix_hint == expected_hint


def test_rule_ids_and_messages_same_with_and_without_splitting(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_config: None,
) -> None:
    cfg_split = _write_bundled_config(pytestconfig, tmp_path / "with")
    cfg_no_split = _write_config_without_splitting(pytestconfig, tmp_path / "without")

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_split))
    reset_config_cache()
    load_config(cfg_split)
    cfg = get_config()
    body = _oversized_body(cfg.repo, cfg.scope_size.max_files + 2)
    enabled = ScopeSizeRules().check(body, [])

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_no_split))
    reset_config_cache()
    load_config(cfg_no_split)
    disabled = ScopeSizeRules().check(body, [])

    assert [v.rule_id for v in enabled] == [v.rule_id for v in disabled]
    assert [v.message for v in enabled] == [v.message for v in disabled]