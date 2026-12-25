"""Decisions applied by dispatch_one: reject, close, pass through, repair, resume, idle wait."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import config as config_mod
from issuesmith import queue as queue_mod
from issuesmith import queue_decision, queue_store
from issuesmith.config import get_config
from issuesmith.queue_store import QueueStore, ResumePayload

OTHER_REPO = "example/other-repo"
SECOND_REPO = "example/second-repo"


def build_env(tmp_path, monkeypatch, *, design_repos=None):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    if design_repos is not None:
        path = tmp_path / "issuesmith.yaml"
        data = yaml.safe_load(path.read_text())
        data["supported_repos"] = [*data["supported_repos"], *design_repos]
        for ph in data["phases"]:
            if ph["name"] == "design":
                ph["repos"] = design_repos
        path.write_text(yaml.safe_dump(data))
        config_mod.reset_config_cache()
    cfg = get_config()
    seed = tmp_path / "seed.yaml"
    seed.write_text(yaml.safe_dump({"idle_minutes": 5}))
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        seed=seed,
        design=cfg.design_phase().name,
        impl=next(p.name for p in cfg.phases if p.role == "implementation" and p.writes_files),
        repo=sorted(cfg.supported_repos)[0],
        now=datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(cfg.timezone)),
    )


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    return build_env(tmp_path, monkeypatch)


def body_for(repo, *, complete=True) -> str:
    if not complete:
        return "no frontmatter here"
    return f"```yaml\ntarget_repo: {repo}\nbase_branch: main\nallow_paths:\n  - src/a.py\n```\n"


def make_issue(env, body=None, labels=()) -> int:
    return env.forge.issue_create("work", body or body_for(env.repo), labels=list(labels))


def enqueue(env, issue, phase=None, **kw) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=phase or env.impl,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
        **kw,
    ).request_id


def tick(env, now=None):
    return queue_mod.dispatch_one(
        now=now or env.now, client=env.forge, store=env.store, seed_path=env.seed, skip_seed=True
    )


def labels_of(env, issue) -> set[str]:
    return {x["name"] for x in env.forge.issue_get(issue, fields=["labels"])["labels"]}


def meta_of(env, rid) -> dict:
    return env.store.snapshot().request_meta.get(rid) or {}


def marker_comments(env, issue, rid, outcome) -> list[str]:
    marker = queue_decision.comment_marker(rid, outcome)
    return [c["body"] for c in env.forge.get_issue_comments(issue) if marker in c["body"]]


def test_unsupported_target_repo_is_rejected_with_label_and_one_comment(env):
    issue = make_issue(env, body_for(OTHER_REPO))
    rid = enqueue(env, issue)

    tick(env)
    tick(env)

    assert meta_of(env, rid)["outcome"] == "rejected"
    assert f"{env.cfg.label_namespace}:rejected" in labels_of(env, issue)
    assert len(marker_comments(env, issue, rid, "rejected")) == 1
    assert rid not in env.store.snapshot().active_order


def test_closed_issue_request_completes_as_closed_without_rejected_label(env):
    issue = make_issue(env)
    rid = enqueue(env, issue)
    env.forge.issue_close(issue)

    tick(env)

    assert meta_of(env, rid)["outcome"] == "closed"
    assert f"{env.cfg.label_namespace}:rejected" not in labels_of(env, issue)
    assert len(marker_comments(env, issue, rid, "closed")) == 1


def test_phase_limited_to_other_repos_passes_through_to_next_phase(tmp_config, tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, design_repos=[SECOND_REPO])
    issue = make_issue(env)
    rid = enqueue(env, issue, env.design)

    result = tick(env)

    assert result.dispatched is False
    assert result.reason == "phase passed through"
    assert meta_of(env, rid)["outcome"] == "passed_through"
    assert env.store.issue_phases(issue)[env.design] == "done"
    nxt = env.cfg.phase(env.design).then
    queued = [env.store.effective_request(env.store.snapshot(), r) for r in env.store.snapshot().active_order]
    assert [(q.issue, q.phase) for q in queued] == [(issue, nxt)]


def design_done_issue(env) -> int:
    done = env.cfg.phase_labels(env.design)[2]
    return make_issue(env, body_for(env.repo, complete=False), labels=[done])


def test_missing_frontmatter_after_design_queues_design_repair(env):
    issue = design_done_issue(env)
    rid = enqueue(env, issue)

    tick(env)

    snap = env.store.snapshot()
    assert meta_of(env, rid)["repair_count"] == 1
    repairs = [r for r in snap.requests.values() if r.source == "queue-repair" and r.issue == issue]
    assert [r.phase for r in repairs] == [env.design]
    assert repairs[0].request_id in snap.active_order
    assert len(marker_comments(env, issue, rid, "repair")) == 1


def test_second_repair_of_same_request_is_rejected(env):
    issue = design_done_issue(env)
    rid = enqueue(env, issue)
    env.store.update_meta(rid, {"repair_count": queue_mod.MAX_REPAIR_PER_REQUEST})

    tick(env)

    assert meta_of(env, rid)["outcome"] == "rejected"
    assert f"{env.cfg.label_namespace}:rejected" in labels_of(env, issue)
    assert not [r for r in env.store.snapshot().requests.values() if r.source == "queue-repair"]


@pytest.fixture
def recover_calls(monkeypatch):
    calls = SimpleNamespace(argvs=[], rc=0)

    def fake_run(argv, *args, **kwargs):
        calls.argvs.append(list(argv))
        return subprocess.CompletedProcess(argv, calls.rc)

    monkeypatch.setattr("issuesmith.resume.subprocess.run", fake_run)
    return calls


def set_done_marker(env, uuid, at) -> None:
    env.cfg.paths.done_dir.mkdir(parents=True, exist_ok=True)
    marker = env.cfg.paths.done_dir / uuid
    marker.write_text("")
    os.utime(marker, (at.timestamp(), at.timestamp()))


def resume_request(env, from_step="implement") -> tuple[int, str]:
    issue = make_issue(env)
    handler = env.cfg.phase(env.impl).handler
    workflow = env.cfg.workflow_name()
    # One exec row for the handler gives the resume a step to restart from.
    env.cfg.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "uuid": "step-1",
        "idempotency_key": f"{workflow}:{handler}:{issue}",
        "annotations": {"step_name": from_step},
        "depends": [],
    }
    env.cfg.paths.exec_jsonl.write_text(json.dumps(row) + "\n")
    set_done_marker(env, "step-1", env.now - timedelta(hours=1))
    payload = ResumePayload(from_step=from_step, handler=handler, workflow=workflow, force=False)
    rid = enqueue(env, issue, resume_payload=payload)
    assert queue_store.RESUME_PAYLOAD_META_KEY in meta_of(env, rid)
    return issue, rid


def test_resume_request_runs_recover_from_payload_step(env, recover_calls):
    issue, rid = resume_request(env, "implement")

    result = tick(env)

    assert result.dispatched is True
    argv = recover_calls.argvs[0]
    assert argv[argv.index("--from") + 1] == "implement"
    assert argv[argv.index("--issue") + 1] == str(issue)
    assert meta_of(env, rid)["outcome"] == "dispatched"


def test_resume_recover_failure_fails_request_and_frees_slot(env, recover_calls):
    recover_calls.rc = 3
    issue, rid = resume_request(env)

    tick(env)

    assert recover_calls.argvs
    assert meta_of(env, rid)["outcome"] == "failed"
    assert meta_of(env, rid)["reason"]
    assert issue not in [e["issue"] for e in env.store.snapshot().in_flight]


def test_pipeline_not_idle_until_idle_minutes_pass_since_last_done_marker(env):
    other = make_issue(env)
    uuid = "finished-step"
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.impl}:{other}"
    paths.exec_jsonl.write_text(json.dumps({"uuid": uuid, "idempotency_key": key}) + "\n")
    set_done_marker(env, uuid, env.now - timedelta(minutes=1))
    issue = make_issue(env)
    rid = enqueue(env, issue)

    early = tick(env)

    assert early.dispatched is False
    assert early.reason == "pipeline not idle"
    assert [e["issue"] for e in env.store.snapshot().in_flight] == []
    assert rid in env.store.snapshot().active_order

    later = tick(env, env.now + timedelta(minutes=10))

    assert later.dispatched is True
    assert later.request_id == rid
