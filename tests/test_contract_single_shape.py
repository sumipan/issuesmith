from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import (
    AC_CHECKBOX_RE,
    acceptance_criteria_section,
    acceptance_criteria_span,
    extract_change_table_rows,
    parse_frontmatter_fields,
    validate_frontmatter,
)
from issuesmith.gate_rules.design_lint_rules import DesignLintRules

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture(autouse=True)
def _config(pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "q" / "issuesmith-queue.jsonl"),
        "queue_state": str(tmp_path / "q" / "issuesmith-queue-state.json"),
        "queue_lock": str(tmp_path / "q" / "issuesmith-queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH", "AGENT_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


DASHES = "---\ntarget_repo: o/r\nbase_branch: main\nallow_paths:\n  - src/**\n---\n"


def test_dashes_block_ignored() -> None:
    assert parse_frontmatter_fields("---\ntarget_repo: a/b\n---\n") == {}


def test_fenced_yaml_read() -> None:
    body = "```yaml\ntarget_repo: a/b\nbase_branch: main\n```\n"
    assert parse_frontmatter_fields(body) == {"target_repo": "a/b", "base_branch": "main"}


def test_validate_on_dashes_body() -> None:
    assert validate_frontmatter(DASHES) == ["target_repo", "base_branch", "allow_paths"]


def _section(table: str) -> str:
    heading = get_config().sections["changed_files"]
    return f"## {heading}\n\n{table}\n"


def test_headerless_table_ignored() -> None:
    text = _section("| src/a.py | modify | x |\n|---|---|---|\n| src/b.py | add | y |")
    assert extract_change_table_rows(text) == []


def test_full_header_table_read() -> None:
    text = _section(
        "| Repository | File path | Change type | Description |\n|---|---|---|---|\n"
        "| o/r | src/a.py | modify | x |"
    )
    assert extract_change_table_rows(text) == [("o/r", "src/a.py", "modify")]


def test_design_lint_hint_for_dashes_body() -> None:
    violations = DesignLintRules().check(DASHES, [])
    hits = [v for v in violations if v.rule_id == "design_lint.yaml_contract.missing_block"]
    assert hits and "---" in (hits[0].fix_hint or "")


def test_language_pack_has_fence_hint() -> None:
    assert "```yaml" in get_config().language.message("queue_decision.missing_yaml_fence")


def _ac_body(heading_line: str | None = None) -> str:
    h = heading_line or f"## {get_config().sections['acceptance_criteria']}"
    return f"## A\n\nx\n\n{h}\n\n- [ ] one\n\n### sub\n\n* [ ] two\n\n## Next\n\n- [ ] other\n"


def test_ac_section_includes_h3_and_stops_at_next_h2() -> None:
    section = acceptance_criteria_section(_ac_body())
    assert section is not None
    assert "two" in section and "other" not in section
    start, end = acceptance_criteria_span(_ac_body())
    assert _ac_body()[start:end] == section


def test_ac_section_decorated_heading() -> None:
    h = f"## 7. {get_config().sections['acceptance_criteria']} (AC)"
    section = acceptance_criteria_section(_ac_body(h))
    assert section is not None and "one" in section


def test_ac_section_missing_is_none() -> None:
    assert acceptance_criteria_section("## A\n\nx\n") is None
    assert acceptance_criteria_span("## A\n\nx\n") is None


def test_ac_checkbox_re_groups() -> None:
    m = AC_CHECKBOX_RE.search("  * [x] done")
    assert m is not None and m.group(1) == "  * " and m.group(2) == "x"
