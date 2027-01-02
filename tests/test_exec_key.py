from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.lines.develop.hooks import parse_line_key
from issuesmith.metrics_events import record_step_started
from issuesmith.observe import _issue_from_key
from issuesmith.observe.dag_state import load_dag_states
from issuesmith.observe.jsonl import issue_from_exec_key, parse_exec_key, workflow_from_exec_key

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.mark.parametrize(
    "key, parsed, issue",
    [
        ("W:develop:7", ("W", "develop", 7, 0), 7),
        ("W:develop:7:2", ("W", "develop", 7, 2), 7),
        ("W::8373:1", None, 8373),
        ("W:develop:abc", None, None),
        ("W:develop:7:x", None, None),
        ("W:develop:7:1:9", None, None),
        ("W::7:x", None, None),
        ("W::7:1:9", None, None),
        ("W:develop:\u00b2", None, None),
        (None, None, None),
    ],
)
def test_exec_key_behaviour(key: object, parsed: object, issue: object) -> None:
    assert parse_exec_key(key) == parsed
    assert issue_from_exec_key(key) == issue


def test_empty_handler_key_is_read_by_observe_but_dropped_by_dag_state(
    tmp_path: Path,
) -> None:
    exec_path = tmp_path / "exec.jsonl"
    exec_path.write_text(
        json.dumps({"uuid": "u1", "idempotency_key": "W::8373:1"}) + "\n",
        encoding="utf-8",
    )
    assert _issue_from_key("W::8373:1") == 8373
    states = load_dag_states(
        exec_path, tmp_path / "done", tmp_path / "running", workflow="W"
    )
    assert 8373 not in states


def test_record_step_started_uses_configured_workflow_name(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text("name: acme\n", encoding="utf-8")
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {**(data.get("paths") or {}), "workflow": str(wf)}
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_TASK_UUID", "task-1")
    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
    reset_config_cache()
    try:
        exec_path = tmp_path / "exec.jsonl"
        exec_path.write_text(
            json.dumps(
                {
                    "uuid": "task-1",
                    "idempotency_key": "acme:develop:12:1",
                    "annotations": {"step_name": "implement"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        metrics = tmp_path / "metrics.jsonl"
        record_step_started(SimpleNamespace(exec_jsonl=exec_path, metrics=metrics))
    finally:
        reset_config_cache()
    event = json.loads(metrics.read_text(encoding="utf-8").splitlines()[0])
    assert event["event"] == "step_started"
    assert event["issue"] == 12
    assert event["workflow"] == "develop"
    assert event["step"] == "implement"


def test_parse_line_key() -> None:
    assert parse_line_key("W:develop:7:2", {"W"}) == ("develop", 7)
    assert parse_line_key("X:develop:7", {"W"}) is None
    assert parse_line_key("W:develop:7:1:9", {"W"}) is None


def test_workflow_from_exec_key() -> None:
    assert workflow_from_exec_key("W:develop:7:2") == "W"
    assert workflow_from_exec_key("W::8373:1") == "W"
    assert workflow_from_exec_key("W:develop:abc") is None
    assert workflow_from_exec_key(None) is None
    assert workflow_from_exec_key("Wx:develop:7") == "Wx"


def test_load_dag_states_keeps_namespace_and_workflow_name_heads(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text("name: acme\n", encoding="utf-8")
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {**(data.get("paths") or {}), "workflow": str(wf)}
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    try:
        from issuesmith.config import get_config

        ns = get_config().label_namespace
        assert ns != "acme"
        exec_path = tmp_path / "exec.jsonl"
        exec_path.write_text(
            "".join(
                json.dumps({"uuid": u, "idempotency_key": k}) + "\n"
                for u, k in (
                    ("u1", f"acme:develop:1:1"),
                    ("u2", f"{ns}:develop:2:1"),
                    ("u3", f"{ns}x:develop:3:1"),
                    ("u4", "other:develop:4:1"),
                )
            ),
            encoding="utf-8",
        )
        states = load_dag_states(exec_path, tmp_path / "done", tmp_path / "running")
    finally:
        reset_config_cache()
    assert sorted(states) == [1, 2]
