"""queue ``dequeue`` and ``release`` driven through ``issuesmith.queue.main``."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from issuesmith import queue as queue_mod
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import get_config, reset_config_cache
from issuesmith.queue_store import QueueStore, WaitingDepsEntry, WaitingDepsTransition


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


def comments(env, issue) -> list[str]:
    return [c.get("body", "") for c in env.forge.get_issue_comments(issue)]


def write_live_dag(env, issue) -> None:
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.phase}:{issue}"
    paths.exec_jsonl.write_text(json.dumps({"uuid": "step-1", "idempotency_key": key}) + "\n")
    running = paths.done_dir.parent / "running"
    running.mkdir(parents=True, exist_ok=True)
    (running / "step-1.json").write_text("{}")


def test_dequeue_removes_request_comments_and_prints_json(env, capsys):
    issue = make_issue(env)
    rid = enqueue(env, issue)

    rc = queue_mod.main(["dequeue", "--request-id", rid, "--reason", "no longer needed"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload == {"request_id": rid, "outcome": "dequeued", "reason": "no longer needed"}
    snap = env.store.snapshot()
    assert rid not in snap.active_order
    assert rid in snap.completed_request_ids
    expected = env.cfg.language.message(
        "queue.dequeued", request_id=rid, reason="no longer needed"
    )
    assert expected in comments(env, issue)


def test_dequeue_waiting_deps_request_removes_waiting_label(env, capsys):
    issue = make_issue(env)
    rid = enqueue(env, issue)
    label = queue_mod._waiting_deps_label()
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
    env.forge.issue_update(issue, labels_add=[label])
    assert [e.request_id for e in env.store.snapshot().waiting_deps] == [rid]

    rc = queue_mod.main(["dequeue", "--request-id", rid])

    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["request_id"] == rid
    assert env.store.snapshot().waiting_deps == ()
    names = [lb["name"] for lb in env.forge.issue_get(issue, fields=["labels"])["labels"]]
    assert label not in names


def test_dequeue_unknown_request_fails_and_keeps_state(env, capsys):
    issue = make_issue(env)
    rid = enqueue(env, issue)
    before = env.store.state_path.read_text()

    rc = queue_mod.main(["dequeue", "--request-id", "does-not-exist"])

    assert rc == ERROR_EXIT["NOT_FOUND"]
    assert "error[NOT_FOUND]" in capsys.readouterr().err
    assert env.store.state_path.read_text() == before
    assert list(env.store.snapshot().active_order) == [rid]


def test_dequeue_missing_issue_still_removes_request(env, capsys):
    missing = 9999
    rid = enqueue(env, missing)

    rc = queue_mod.main(["dequeue", "--request-id", rid, "--reason", "gone"])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err.strip() != ""
    assert str(missing) in captured.err
    assert rid not in env.store.snapshot().active_order


def test_release_frees_in_flight_entry(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "claude", role="design")

    rc = queue_mod.main(["release", "--issue", str(issue)])

    assert rc == 0
    assert f"released in_flight #{issue}" in capsys.readouterr().out
    assert not list(env.store.snapshot().in_flight)


def test_release_json_prints_entry_fields(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "claude", role="design")

    rc = queue_mod.main(["release", "--issue", str(issue), "--json"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["issue"] == issue
    assert payload["role"] == "design"


def test_release_conflicts_while_task_runs(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "claude", phase=env.phase)
    write_live_dag(env, issue)

    rc = queue_mod.main(["release", "--issue", str(issue)])

    assert rc == ERROR_EXIT["CONFLICT"]
    assert "error[CONFLICT]" in capsys.readouterr().err
    assert [e["issue"] for e in env.store.snapshot().in_flight] == [issue]


def test_release_without_entry_fails_not_found(env, capsys):
    issue = make_issue(env)

    rc = queue_mod.main(["release", "--issue", str(issue)])

    assert rc == ERROR_EXIT["NOT_FOUND"]
    assert "error[NOT_FOUND]" in capsys.readouterr().err
