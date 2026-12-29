from __future__ import annotations

import pytest
import yaml

from issuesmith import config, engine
from issuesmith.lines import extract_line


@pytest.fixture
def extracted(tmp_path, monkeypatch):
    extract_line("develop", tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    monkeypatch.chdir(tmp_path)
    config.reset_config_cache()
    yield tmp_path
    config.reset_config_cache()


def _drift_errors(needle: str) -> list[str]:
    return [e for e in engine.check_state() if needle in e]


def _edit_workflow(root, edit) -> None:
    path = root / "workflows/develop/workflow.yml"
    data = yaml.safe_load(path.read_text())
    edit(data["handlers"]["develop"])
    path.write_text(yaml.safe_dump(data))


def test_extracted_develop_line_has_no_missing_steps(extracted):
    assert _drift_errors("missing from workflow") == []


def test_removed_verify_step_is_reported_without_repair(extracted):
    def drop(handler):
        handler["steps"] = [s for s in handler["steps"] if s["id"] != "verify"]

    _edit_workflow(extracted, drop)
    errors = _drift_errors("missing from workflow")
    assert len(errors) == 1
    assert "verify" in errors[0]
    assert "repair" not in errors[0]


def test_repair_step_in_workflow_must_be_shell_bash(extracted):
    def add(handler):
        handler["steps"].append({"id": "repair", "engine": "claude", "model": "x"})

    _edit_workflow(extracted, add)
    errors = _drift_errors("workflow drift")
    assert any("repair=claude/x expected shell/bash" in e for e in errors)
