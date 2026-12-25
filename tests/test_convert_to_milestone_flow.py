"""convert_to_milestone: cancel requests, labels, milestone, requeue, dry run, config guard."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import convert_to_milestone as ctm
from issuesmith.config import get_config, reset_config_cache
from issuesmith.queue_store import QueueStore


def _write_cfg(path, tmp_path, *, drop_milestone=False):
    data = yaml.safe_load(path.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "exec_jsonl": str(tmp_path / "exec.jsonl"),
            "done_dir": str(tmp_path / "jobs" / "done"),
        }
    )
    handlers = {
        ph["handler"]: {"steps": [{"id": step} for step in ph.get("steps") or [ph["entry_step"]]]}
        for ph in data["phases"]
    }
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(yaml.safe_dump({"handlers": handlers}))
    data["paths"]["workflow"] = str(workflow)
    if drop_milestone:
        data.pop("milestone_label", None)
        data.setdefault("milestone_chain", {})["enabled"] = False
    path.write_text(yaml.safe_dump(data))
    reset_config_cache()


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    _write_cfg(tmp_config, tmp_path)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _forge():
    return get_forge()


def _issue(labels=None):
    return _forge().issue_create("work", "body", labels=labels)


def _labels(issue):
    return {lab["name"] for lab in _forge().issue_get(issue, fields=["labels"])["labels"]}


def _milestone(issue):
    return _forge().issue_get(issue, fields=["milestone"])["milestone"]


def _jobs(tmp_path):
    return tmp_path / "jobs"


def _running(tmp_path, uuid, payload=None):
    d = _jobs(tmp_path) / "running"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{uuid}.json").write_text(json.dumps(payload or {}))


def _cancelled(tmp_path):
    d = _jobs(tmp_path) / "cancel"
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def _exec(tmp_path, *records):
    with (tmp_path / "exec.jsonl").open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _stale_labels():
    cfg = get_config()
    ns = cfg.label_namespace
    return [
        f"{ns}:{cfg.implementation_phase().name}-ready",
        f"{ns}:{cfg.split_phase().name}-done",
    ]


def _requests(issue):
    return [r for r in QueueStore().snapshot().requests.values() if r.issue == issue]


# 1 cancel requests
def test_cancel_for_running_record_with_issue(env, capsys):
    issue = _issue()
    _running(env, "aaaa-1", {"issue": issue})
    _running(env, "bbbb-2", {"issue": issue + 1000})
    assert ctm.convert_to_milestone(issue) == 0
    assert _cancelled(env) == ["aaaa-1"]
    assert "aaaa-1" in capsys.readouterr().out


def test_cancel_for_uuid_linked_through_exec_jsonl(env):
    issue = _issue()
    wf = get_config().workflow_name()
    _running(env, "cccc-via-issue")
    _running(env, "dddd-via-key")
    _running(env, "eeee-other")
    _running(env, "ffff-other-key")
    _exec(
        env,
        {"uuid": "cccc-via-issue", "issue": issue},
        {"uuid": "dddd-via-key", "idempotency_key": f"{wf}:h:{issue}"},
        {"uuid": "eeee-other", "issue": issue + 1000},
        {"uuid": "ffff-other-key", "idempotency_key": f"{wf}:h:{issue + 1000}"},
    )
    assert ctm.convert_to_milestone(issue) == 0
    assert _cancelled(env) == ["cccc-via-issue", "dddd-via-key"]


# 2 labels
def test_labels_stripped_added_and_design_recorded(env):
    cfg = get_config()
    stale = _stale_labels()
    keep = f"{cfg.label_namespace}:unrelated-thing"
    issue = _issue(labels=[*stale, keep])
    assert set(stale) <= _labels(issue)
    assert ctm.convert_to_milestone(issue) == 0
    labels = _labels(issue)
    assert not set(stale) & labels
    assert keep in labels
    assert cfg.milestone_label in labels
    # The design "done" record is replaced by the requeue to the design phase,
    # so the end state shows the design phase as not done.
    phases = QueueStore().snapshot().issue_phases[issue]
    assert phases.get(cfg.design_phase().name) != "done"


# 3 milestone
def test_milestone_created_and_attached(env):
    issue = _issue()
    assert _milestone(issue) is None
    assert ctm.convert_to_milestone(issue) == 0
    ms = _milestone(issue)
    assert ms is not None
    titles = [m["title"] for m in _forge().milestone_list()]
    assert titles == [ms["title"]]
    assert ms["title"].startswith(f"{issue}-")


def test_existing_milestone_with_title_is_attached(env, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2030, 1, 2, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(ctm, "datetime", FixedDatetime)
    issue = _issue()
    number = _forge().milestone_create(f"{issue}-20300102")
    assert ctm.convert_to_milestone(issue) == 0
    assert _milestone(issue)["number"] == number
    assert len(_forge().milestone_list()) == 1


def test_attached_milestone_is_kept(env):
    issue = _issue()
    number = _forge().milestone_create("manual")
    _forge().issue_update(issue, milestone=number)
    assert ctm.convert_to_milestone(issue) == 0
    assert _milestone(issue)["number"] == number
    assert [m["title"] for m in _forge().milestone_list()] == ["manual"]


# 4 requeue
def test_in_flight_removed_and_design_requeued(env, capsys):
    issue = _issue()
    design = get_config().design_phase().name
    QueueStore().add_in_flight(issue, "engine", phase=design)
    assert [e["issue"] for e in QueueStore().snapshot().in_flight] == [issue]
    assert ctm.convert_to_milestone(issue) == 0
    snap = QueueStore().snapshot()
    assert snap.in_flight == []
    reqs = _requests(issue)
    assert [r.phase for r in reqs] == [design]
    assert reqs[0].request_id in snap.active_order


# 5 dry run
def _state(issue):
    snap = QueueStore().snapshot()
    return (
        _labels(issue),
        _milestone(issue),
        _forge().milestone_list(),
        snap.in_flight,
        sorted(snap.requests),
    )


@pytest.mark.parametrize("via_main", [False, True])
def test_dry_run_changes_nothing(env, capsys, via_main):
    issue = _issue(labels=_stale_labels())
    design = get_config().design_phase().name
    _running(env, "aaaa-1", {"issue": issue})
    QueueStore().add_in_flight(issue, "engine", phase=design)
    before = _state(issue)
    if via_main:
        rc = ctm.main([str(issue), "--dry-run"])
    else:
        rc = ctm.convert_to_milestone(issue, dry_run=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert _state(issue) == before
    assert _cancelled(env) == []
    assert not (_jobs(env) / "cancel").exists()
    assert "aaaa-1" in out
    assert str(issue) in out
    assert design in out
    assert "done" in out


# 6 missing milestone label
def test_missing_milestone_label_fails_before_changes(env, tmp_config, tmp_path, capsys):
    _write_cfg(tmp_config, tmp_path, drop_milestone=True)
    assert not get_config().milestone_label
    issue = _issue(labels=["issuesmith:keep"])
    _running(env, "aaaa-1", {"issue": issue})
    before = _labels(issue)
    rc = ctm.convert_to_milestone(issue)
    assert rc != 0
    assert _cancelled(env) == []
    assert _labels(issue) == before
    assert _milestone(issue) is None
    assert _requests(issue) == []
