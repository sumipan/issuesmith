"""queue ``status``, ``audit`` and ``doctor`` driven through ``issuesmith.queue.main``."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
import yaml

from issuesmith import queue as queue_mod
from issuesmith.config import get_config, reset_config_cache
from issuesmith.queue_store import (
    QueueBlock,
    QueueStore,
    WaitingDepsEntry,
    WaitingDepsTransition,
)


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    data = yaml.safe_load(tmp_config.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "exec_jsonl": str(tmp_path / "jobs" / "exec.jsonl"),
            "done_dir": str(tmp_path / "jobs" / "done"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_config))
    reset_config_cache()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    cfg = get_config()
    return SimpleNamespace(
        cfg=cfg,
        forge=queue_mod.get_forge(repo=cfg.repo),
        store=QueueStore(),
        phase=next(p for p in cfg.phases if p.writes_files).name,
    )


def make_issue(env) -> int:
    return env.forge.issue_create("work", "body", labels=[])


def enqueue(env, issue) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=env.phase,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
    ).request_id


def edit_state(env, **patch) -> None:
    state = json.loads(env.store.state_path.read_text())
    state.update(patch)
    env.store.state_path.write_text(json.dumps(state))


def write_live_dag(env, issue) -> None:
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.phase}:{issue}"
    paths.exec_jsonl.write_text(json.dumps({"uuid": "step-1", "idempotency_key": key}) + "\n")
    running = paths.done_dir.parent / "running"
    running.mkdir(parents=True, exist_ok=True)
    (running / "step-1.json").write_text("{}")


def last_json(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def park(env, rid, issue) -> None:
    env.store.apply_waiting_deps(
        WaitingDepsTransition(
            park=(
                WaitingDepsEntry(
                    request_id=rid,
                    issue=issue,
                    phase=env.phase,
                    priority="normal",
                    source="manual",
                    parked_at="2026-01-01T00:00:00+00:00",
                ),
            ),
            restore=(),
            label_add=(issue,),
            label_remove=(),
        )
    )


BLOCK = QueueBlock(
    scope="all", kind="maintenance", reason="deploy freeze", until=None, set_by="tester"
)


# --- status ---------------------------------------------------------------


def test_status_lists_requests_in_flight_waiting_and_blocks(env, capsys):
    queued, parked, running = make_issue(env), make_issue(env), make_issue(env)
    rid = enqueue(env, queued)
    parked_rid = enqueue(env, parked)
    park(env, parked_rid, parked)
    env.store.add_in_flight(running, "claude", role="design")
    env.store.add_block(BLOCK)

    assert queue_mod.main(["status"]) == 0

    out = capsys.readouterr().out
    assert f"{rid[:8]}… issue=#{queued} phase={env.phase}" in out
    assert f"in_flight issue=#{running} engine=claude role=design" in out
    assert f"waiting_deps: 1 (#{parked})" in out
    assert "block scope=all kind=maintenance reason='deploy freeze'" in out
    assert "set_by=tester" in out


def test_status_json_prints_one_object_with_same_content(env, capsys):
    queued, running = make_issue(env), make_issue(env)
    enqueue(env, queued)
    env.store.add_in_flight(running, "claude", role="design")
    env.store.add_block(BLOCK)

    assert queue_mod.main(["status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["active"] == 1
    assert [e["issue"] for e in payload["plan"]] == [queued]
    assert [e["issue"] for e in payload["in_flight"]] == [running]
    assert payload["blocks"] == [BLOCK.to_dict()]


def test_status_json_lists_open_andons_without_issue(env, capsys):
    assert queue_mod.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["observe_andons"] == []
    env.store.set_observe_open_andons(
        [{"id": "observe:0:main_red:0", "kind": "broken", "summary": "red", "evidence": "e"}],
        now="t",
    )
    assert queue_mod.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["observe_andons"] == [
        {"id": "observe:0:main_red:0", "kind": "broken", "summary": "red"}
    ]
    assert queue_mod.main(["status"]) == 0
    assert "  - observe andon id=observe:0:main_red:0 kind=broken summary=red" in (
        capsys.readouterr().out
    )


def test_status_json_lists_waiting_deps(env, capsys):
    issue = make_issue(env)
    rid = enqueue(env, issue)
    park(env, rid, issue)

    assert queue_mod.main(["status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [(e["request_id"], e["issue"]) for e in payload["waiting_deps"]] == [(rid, issue)]
    assert payload["active"] == 0


# --- audit ----------------------------------------------------------------


def test_audit_sound_queue_returns_zero(env, capsys):
    enqueue(env, make_issue(env))

    assert queue_mod.main(["audit"]) == 0
    assert "AUDIT OK" in capsys.readouterr().out

    assert queue_mod.main(["audit", "--json"]) == 0
    assert last_json(capsys) == {"ok": True, "purged": [], "errors": []}


def test_audit_active_id_also_completed(env, capsys):
    rid = enqueue(env, make_issue(env))
    edit_state(env, completed_request_ids=[rid])

    assert queue_mod.main(["audit"]) == 1
    assert "AUDIT FAIL: active_order intersects completed_request_ids" in capsys.readouterr().out

    assert queue_mod.main(["audit", "--json"]) == 1
    payload = last_json(capsys)
    assert payload["ok"] is False
    assert payload["errors"] == ["active_order intersects completed_request_ids"]


def test_audit_duplicate_active_issue_and_phase(env, capsys):
    issue = make_issue(env)
    rid = enqueue(env, issue)
    snap = env.store.snapshot()
    twin_id = str(uuid.uuid4())
    twin = snap.requests[rid].to_dict() | {"request_id": twin_id}
    with env.store.queue_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(twin) + "\n")
    edit_state(env, active_order=[rid, twin_id])

    assert queue_mod.main(["audit"]) == 1
    assert f"AUDIT FAIL: duplicate active ({issue}, '{env.phase}')" in capsys.readouterr().out

    assert queue_mod.main(["audit", "--json"]) == 1
    assert last_json(capsys)["errors"] == [f"duplicate active ({issue}, '{env.phase}')"]


def test_audit_triaged_revision_above_revision(env, capsys):
    enqueue(env, make_issue(env))
    revision = env.store.snapshot().revision
    edit_state(env, last_triaged_revision=revision + 5)

    assert queue_mod.main(["audit"]) == 1
    assert "AUDIT FAIL: last_triaged_revision > revision" in capsys.readouterr().out

    assert queue_mod.main(["audit", "--json"]) == 1
    assert last_json(capsys)["errors"] == ["last_triaged_revision > revision"]


def test_audit_purges_active_ids_without_request(env, capsys):
    rid = enqueue(env, make_issue(env))
    edit_state(env, active_order=[rid, "ghost-request"])

    assert queue_mod.main(["audit"]) == 0
    out = capsys.readouterr().out
    assert "purged orphan active_order ids: ghost-request" in out
    assert "AUDIT OK" in out
    assert list(env.store.snapshot().active_order) == [rid]


def test_audit_json_reports_purged_ids(env, capsys):
    rid = enqueue(env, make_issue(env))
    edit_state(env, active_order=[rid, "ghost-request"])

    assert queue_mod.main(["audit", "--json"]) == 0
    assert last_json(capsys) == {"ok": True, "purged": ["ghost-request"], "errors": []}


# --- doctor ---------------------------------------------------------------


def test_doctor_reports_running_task_without_in_flight_entry(env, capsys):
    issue = make_issue(env)
    env.store.set_issue_phases(issue, {env.phase: "running"})
    write_live_dag(env, issue)

    assert queue_mod.main(["doctor", "--json"]) == 1
    payload = last_json(capsys)
    assert payload["ok"] is False
    assert payload["untracked_running_issues"] == [issue]


def test_doctor_tracked_running_task_is_not_reported(env, capsys):
    issue = make_issue(env)
    env.store.set_issue_phases(issue, {env.phase: "running"})
    env.store.add_in_flight(issue, "claude", phase=env.phase)
    write_live_dag(env, issue)

    assert queue_mod.main(["doctor", "--json"]) == 0
    assert last_json(capsys)["untracked_running_issues"] == []


def test_doctor_reports_in_flight_entry_of_closed_issue(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "claude", phase=env.phase)
    env.forge.issue_close(issue)

    assert queue_mod.main(["doctor", "--json"]) == 1
    payload = last_json(capsys)
    assert payload["ok"] is False
    assert payload["stale_in_flight_issues"] == [issue]


def test_doctor_reports_orphan_active_id(env, capsys):
    enqueue(env, make_issue(env))
    edit_state(env, active_order=["ghost-request"])

    assert queue_mod.main(["doctor", "--json"]) == 1
    assert last_json(capsys)["orphan_active_order_ids"] == ["ghost-request"]
