from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import extract_change_table_rows, normalize_path
from issuesmith.gate_rules.change_table_scope import ChangeTableScopeRules

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
RULE = "change_table_scope.outside_allow_paths"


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


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("`src/x.py` line 10", "src/x.py"),
        ("`src/x.py` (new)", "src/x.py"),
        ("`src/x.py`", "src/x.py"),
        ("`src/x.py (new)`", "src/x.py"),
        ("src/x.py (new)", "src/x.py"),
        ("src/x.py line 10", "src/x.py line 10"),
        ("`a.py`, `b.py`", "a.py`, `b.py"),
    ],
)
def test_normalize_path(cell: str, expected: str) -> None:
    assert normalize_path(cell) == expected


def _body(cell: str, allow: list[str], repo: str = "o/r", allow_key: str = "allow_paths") -> str:
    allow_yaml = "".join(f"  - {a}\n" for a in allow)
    cfg = get_config()
    cols = cfg.language.change_table_columns
    return (
        f"```yaml\ntarget_repo: o/r\nbase_branch: main\n{allow_key}:\n{allow_yaml}```\n\n"
        f"## {cfg.sections['changed_files']}\n\n"
        f"| {cols[0]} | {cols[1]} | {cols[2]} | x |\n"
        "|---|---|---|---|\n"
        f"| {repo} | {cell} | modify | x |\n"
    )


def test_rows_use_code_span_path() -> None:
    rows = extract_change_table_rows(_body("`src/x.py` line 10", ["src/x.py"]))
    assert [r[1] for r in rows] == ["src/x.py"]


def test_gate_accepts_text_after_code_span() -> None:
    body = _body("`src/x.py` line 10", ["src/x.py"])
    assert not [v for v in ChangeTableScopeRules().check(body, []) if v.rule_id == RULE]


def test_gate_rejects_two_code_spans() -> None:
    body = _body("`a.py`, `b.py`", ["a.py", "b.py"])
    assert [v for v in ChangeTableScopeRules().check(body, []) if v.rule_id == RULE]


def test_fix_hint_target_repo() -> None:
    body = _body("`src/y.py`", ["src/x.py"])
    hints = [v.fix_hint for v in ChangeTableScopeRules().check(body, [])]
    assert hints
    assert all("write only the path in the path cell" in h for h in hints)


def test_fix_hint_host_repo() -> None:
    host = get_config().repo
    body = _body("`src/y.py`", ["src/x.py"], repo=host, allow_key="host_allow_paths")
    hints = [v.fix_hint for v in ChangeTableScopeRules().check(body, [])]
    assert hints
    assert all("write only the path in the path cell" in h for h in hints)
