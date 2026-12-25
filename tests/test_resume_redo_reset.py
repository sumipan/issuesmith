"""Redo counts restart on an accepted resume and stay untouched on a refused one."""

from __future__ import annotations

import json

import pytest
import yaml
from ghdag.status import StepStatus

from issuesmith import resume
from issuesmith.config import get_config, reset_config_cache
from issuesmith.resume_findings import record_check_findings

_CONFIG = {
    "repo": "o/a",
    "supported_repos": ["o/a"],
    "phases": [
        {"name": "p", "role": "implementation", "entry_step": "implement", "handler": "develop"}
    ],
    "steps": {
        "implement": {"module": "x.y"},
        "review": {"module": "x.y", "check_of": "implement"},
    },
}
ISSUE = 7


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(yaml.safe_dump(_CONFIG))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    monkeypatch.setattr(resume, "_run_ghdag_recover", lambda *a, **k: 0)
    monkeypatch.setattr(resume, "_restore_running_state", lambda *a, **k: None)
    d = get_config().paths.exec_jsonl.parent
    (d / "redo").mkdir(parents=True, exist_ok=True)
    yield d
    reset_config_cache()


def _st(name, status, uuid, depends=(), result=None):
    return StepStatus(
        uuid=uuid, step_name=name, depends=list(depends), status=status,
        started_at=None, elapsed_sec=None, result_path=result,
    )


def test_used_is_reset_and_attempts_are_kept(jobs, capsys):
    state = {"used": 2, "max": 2, "steps": {"u-r": {"attempt": 2}}, "reason_path": "x"}
    path = jobs / "redo" / "u-r.json"
    path.write_text(json.dumps(state))
    steps = [_st("implement", "failed", "u-i"), _st("review", "failed", "u-r", ["u-i"])]
    assert resume._recover_and_restore(ISSUE, "develop", "implement", "w", steps) == 0
    after = json.loads(path.read_text())
    assert after["used"] == 0 < after["max"]
    assert after["steps"] == state["steps"] and after["reason_path"] == "x"
    assert "reset redo count: review (u-r)" in capsys.readouterr().err


def test_uuid_is_matched_in_lower_case(jobs):
    path = jobs / "redo" / "abc.json"
    path.write_text(json.dumps({"used": 3}))
    steps = [_st("implement", "failed", "U-I"), _st("review", "failed", "ABC", ["U-I"])]
    resume._recover_and_restore(ISSUE, "develop", "implement", "w", steps)
    assert json.loads(path.read_text())["used"] == 0


def test_missing_state_file_creates_nothing(jobs):
    steps = [_st("implement", "failed", "u-i"), _st("review", "failed", "u-r", ["u-i"])]
    assert resume._recover_and_restore(ISSUE, "develop", "implement", "w", steps) == 0
    assert list((jobs / "redo").iterdir()) == []


def test_unreadable_state_is_skipped_with_warning(jobs, capsys):
    path = jobs / "redo" / "u-r.json"
    path.write_text("not json")
    steps = [_st("implement", "failed", "u-i"), _st("review", "failed", "u-r", ["u-i"])]
    assert resume._recover_and_restore(ISSUE, "develop", "implement", "w", steps) == 0
    assert path.read_text() == "not json"
    assert "warning" in capsys.readouterr().err


def test_refused_resume_changes_nothing(jobs, tmp_path):
    redo = jobs / "redo" / "u-r.json"
    redo.write_text(json.dumps({"used": 2}))
    result = tmp_path / "review.out"
    result.write_text("rejected")
    record_check_findings(ISSUE, "review", "implement", "h", [])
    findings = jobs / "resume-findings" / str(ISSUE) / "review.json"
    before = findings.read_text()
    steps = [
        _st("implement", "failed", "u-i"),
        _st("review", "failed", "u-r", ["u-i"], str(result)),
        _st("publish", "pending", "u-p", ["u-r"]),
    ]
    rc = resume._validate_and_recover_from_step(
        ISSUE, "publish", "develop", "w", steps, mark_done=None, force=False
    )
    assert rc == 1
    assert json.loads(redo.read_text()) == {"used": 2}
    assert result.read_text() == "rejected"
    assert findings.read_text() == before
    assert not (jobs / "resume-findings" / str(ISSUE) / "pending-publish.json").exists()
