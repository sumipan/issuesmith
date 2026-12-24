from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import (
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
