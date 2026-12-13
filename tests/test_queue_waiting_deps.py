"""Queue waiting_deps parking for unresolved dependencies."""

from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

pytest_plugins = ("tests.test_queue_phase_chain",)

from issuesmith.queue_store import (  # noqa: E402
    QueueRequest,
    QueueSnapshot,
    QueueStore,
    WaitingDepsEntry,
    waiting_deps_transition,
)
from tests._queue_helpers import _NOW, _store  # noqa: E402
from tests.test_queue_phase_chain import _patch_paths  # noqa: E402

_FIXED_NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
_JST = ZoneInfo("Asia/Tokyo")

_DEP_COL = "Dependency"


def _minimal_snap(**overrides) -> QueueSnapshot:
    base = dict(
        schema_version=1,
        revision=1,
        active_order=[],
        completed_request_ids=[],
        last_triaged_revision=0,
        halt=False,
        halt_reason=None,
        requests={},
        waiting_deps=(),
    )
    base.update(overrides)
    return QueueSnapshot(**base)


def _deps_body(dep: int) -> str:
    return (
        "```yaml\n"
        "target_repo: example/host\n"
        "base_branch: main\n"
        "allow_paths:\n"
        '  - "src/**"\n'
        "```\n\n"
        "## Dependencies\n\n"
        f"| # | {_DEP_COL} |\n"
        "|---|---|\n"
        f"| 1 | #{dep} |\n"
    )


def _unparsed_body(mentioned: int) -> str:
    return (
        "```yaml\n"
        "target_repo: example/host\n"
        "base_branch: main\n"
        "allow_paths:\n"
        '  - "src/**"\n'
        "```\n\n"
        "## Dependencies\n\n"
        f"waits for #{mentioned}\n"
    )


class _TrackingClient:
    def __init__(self, issues: dict[int, dict]):
        self.issues = {n: dict(row) for n, row in issues.items()}
        self.updates: list[tuple[int, list[str] | None, list[str] | None]] = []

    def issue_get(self, number, fields=None):
        row = dict(self.issues[number])
        row.setdefault("number", number)
        if fields:
            return {k: row.get(k) for k in fields if k in row or k == "number"}
        return row

    def issue_update(self, number, *, labels_add=None, labels_remove=None):
        self.updates.append((number, labels_add, labels_remove))
        row = self.issues.setdefault(number, {"labels": []})
        names = [
            lab.get("name") if isinstance(lab, dict) else lab
            for lab in (row.get("labels") or [])
        ]
        for lab in labels_remove or []:
            names = [n for n in names if n != lab]
        for lab in labels_add or []:
            if lab not in names:
                names.append(lab)
        row["labels"] = [{"name": n} for n in names]

    def get_issue_comments(self, number):
        return []

    def issue_comment(self, number, body):
        return None


def _open_issues_rows(client: _TrackingClient) -> list[dict]:
    return [
        {
            "number": n,
            "title": str(row.get("title", "")),
            "state": "open",
            "body": row.get("body", ""),
            "labels": row.get("labels", []),
        }
        for n, row in client.issues.items()
        if str(row.get("state", "OPEN")).upper() == "OPEN"
    ]


def test_transition_parks_blocked_active_request():
    """Refs sumipan/nexus#9258 AC1."""
    rid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    req = QueueRequest(
        request_id=rid,
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_at=_NOW,
        requested_by=("alice",),
    )
    snap = _minimal_snap(active_order=[rid], requests={rid: req})
    transition = waiting_deps_transition(snap, {rid: True}, now=_FIXED_NOW)
    assert len(transition.park) == 1
    entry = transition.park[0]
    assert entry.issue == 10
    assert entry.phase == "draft"
    assert entry.priority == "high"
    assert entry.source == "skill"
    assert entry.parked_at == _FIXED_NOW.astimezone(timezone.utc).isoformat()
    assert transition.restore == ()
    assert transition.label_add == (10,)
    assert transition.label_remove == ()


def test_transition_restores_oldest_parked_first():
    """Refs sumipan/nexus#9258 AC2."""
    e1 = WaitingDepsEntry("r1", 11, "draft", "normal", "skill", "2026-09-01T00:00:00+00:00")
    e2 = WaitingDepsEntry("r2", 12, "draft", "normal", "skill", "2026-09-01T01:00:00+00:00")
    snap = _minimal_snap(waiting_deps=(e1, e2))
    transition = waiting_deps_transition(
        snap, {"r1": False, "r2": False}, now=_FIXED_NOW
    )
    assert [e.request_id for e in transition.restore] == ["r1", "r2"]
    assert transition.label_remove == (11, 12)


def test_transition_ignores_requests_without_verdict():
    """Refs sumipan/nexus#9258 AC3."""
    rid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    req = QueueRequest(
        request_id=rid,
        issue=20,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_at=_NOW,
        requested_by=("bot",),
    )
    parked = WaitingDepsEntry(
        rid, 20, "draft", "normal", "skill", "2026-09-01T00:00:00+00:00"
    )
    snap = _minimal_snap(active_order=[rid], requests={rid: req}, waiting_deps=(parked,))
    transition = waiting_deps_transition(snap, {}, now=_FIXED_NOW)
    assert transition.park == ()
    assert transition.restore == ()


def test_snapshot_does_not_readd_parked_request(tmp_path):
    """Refs sumipan/nexus#9258 AC5."""
    store = _store(tmp_path)
    result = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
        request_id="cccccccc-cccc-cccc-cccc-cccccccccccc",
    )
    snap = store.snapshot()
    transition = waiting_deps_transition(snap, {result.request_id: True}, now=_FIXED_NOW)
    store.apply_waiting_deps(transition)

    store2 = QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )
    snap2 = store2.snapshot()
    assert result.request_id not in snap2.active_order
    assert any(e.request_id == result.request_id for e in snap2.waiting_deps)


def test_tick_parks_request_and_labels_once(tmp_path, monkeypatch, issuesmith_config):
    """Refs sumipan/nexus#9258 AC4."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    body = _deps_body(99)
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )

    class _Prod(_TrackingClient):
        def __init__(self):
            super().__init__(client.issues)

        def list_issues(self, **kwargs):
            return _open_issues_rows(self)

    prod = _Prod()
    prod.list_issues = lambda **kwargs: _open_issues_rows(prod)  # type: ignore[method-assign]
    monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
    monkeypatch.setattr(qmod, "_list_open_issues", lambda c: _open_issues_rows(prod))
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda snap, idle, now: True)
    monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])
    store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    now = datetime(2026, 9, 3, 12, 0, tzinfo=_JST)
    for _ in range(2):
        qmod.dispatch_one(now=now, client=prod, store=store, skip_seed=True)
    snap = store.snapshot()
    assert snap.active_order == []
    assert len(snap.waiting_deps) == 1
    adds = [
        upd
        for upd in prod.updates
        if upd[1] and "issuesmith:waiting-deps" in (upd[1] or [])
    ]
    assert len(adds) == 1


def test_enqueue_parks_request_when_deps_open(tmp_path, monkeypatch, issuesmith_config):
    """Refs sumipan/nexus#9258 AC6."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    body = _deps_body(99)
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )
    monkeypatch.setattr(qmod, "get_forge", lambda repo=None: client)
    monkeypatch.setattr(qmod, "REPO", "example/host")
    args = Namespace(
        queue_path=None,
        state_path=None,
        lock_path=None,
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by="alice",
        force=False,
    )
    monkeypatch.setattr(qmod, "QueueStore", lambda **kw: store)
    rc = qmod._cmd_enqueue(args)
    assert rc == 0
    snap = store.snapshot()
    assert snap.active_order == []
    assert len(snap.waiting_deps) == 1


def test_enqueue_merges_into_parked_request(tmp_path, monkeypatch, issuesmith_config):
    """Refs sumipan/nexus#9258 AC7."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    snap = store.snapshot()
    store.apply_waiting_deps(
        waiting_deps_transition(snap, {rid: True}, now=_FIXED_NOW)
    )
    body = _deps_body(99)
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )
    monkeypatch.setattr(qmod, "get_forge", lambda repo=None: client)
    args = Namespace(
        queue_path=None,
        state_path=None,
        lock_path=None,
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by="bob",
        force=False,
    )
    monkeypatch.setattr(qmod, "QueueStore", lambda **kw: store)
    rc = qmod._cmd_enqueue(args)
    assert rc == 0
    snap = store.snapshot()
    assert len(snap.requests) == 1
    assert snap.active_order == []
    assert len(snap.waiting_deps) == 1
    assert snap.waiting_deps[0].request_id == rid


def test_tick_restores_and_dispatches_when_deps_done(
    tmp_path, monkeypatch, issuesmith_config
):
    """Refs sumipan/nexus#9258 AC8."""
    from issuesmith import queue as qmod
    from tests._queue_helpers import _ProdShapeClient

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    body = _deps_body(99)
    req_id = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    issues = {
        10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
        99: {"state": "OPEN", "title": "dep", "labels": []},
    }
    base = _ProdShapeClient(
        issues=issues,
        open_issue_rows=[
            {
                "number": 10,
                "title": "t",
                "state": "open",
                "body": body,
                "labels": [],
            }
        ],
    )

    class _DispatchClient(_TrackingClient):
        def get_issue_comments(self, number):
            return base.get_issue_comments(number)

        def issue_comment(self, number, body):
            return base.issue_comment(number, body)

        def issue_update(self, number, *, labels_add=None, labels_remove=None):
            self.updates.append((number, labels_add, labels_remove))
            return base.issue_update(
                number, labels_add=labels_add, labels_remove=labels_remove
            )

        def pr_list(self, *args, **kwargs):
            return base.pr_list(*args, **kwargs)

    tracking = _DispatchClient(issues)

    monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
    monkeypatch.setattr(qmod, "_list_open_issues", lambda c: _open_issues_rows(tracking))
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda snap, idle, now: True)
    monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])
    monkeypatch.setattr(qmod, "_handler_key_consumed", lambda handler, issue: False)
    monkeypatch.setattr(qmod, "_trigger_ghdag_redispatch", lambda issue, handler, reason: 0)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=_JST)
    qmod.dispatch_one(now=now, client=tracking, store=store, skip_seed=True)
    snap = store.snapshot()
    assert any(e.request_id == req_id for e in snap.waiting_deps)
    tracking.issues[99]["state"] = "CLOSED"
    tracking.issues[99]["state_reason"] = "completed"
    result = qmod.dispatch_one(now=now, client=tracking, store=store, skip_seed=True)
    meta = store.snapshot().request_meta.get(req_id) or {}
    assert meta.get("outcome") == "dispatched"
    removes = [
        upd for upd in tracking.updates if upd[2] and "issuesmith:waiting-deps" in upd[2]
    ]
    assert removes
    assert result.dispatched or meta.get("outcome") == "dispatched"


def test_status_json_lists_waiting_deps_outside_active(
    tmp_path, monkeypatch, issuesmith_config
):
    """Refs sumipan/nexus#9258 AC9."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    store.apply_waiting_deps(
        waiting_deps_transition(store.snapshot(), {rid: True}, now=_FIXED_NOW)
    )
    monkeypatch.setattr(qmod, "get_forge", lambda repo=None: (_ for _ in ()).throw(RuntimeError()))
    payload = qmod.status_payload(
        queue_path=store.queue_path,
        state_path=store.state_path,
        lock_path=store.lock_path,
    )
    assert payload["active"] == 0
    assert payload["waiting_deps"][0]["issue"] == 10


def test_unparsed_dependency_section_stays_in_queue(
    tmp_path, monkeypatch, issuesmith_config
):
    """Refs sumipan/nexus#9258 AC10."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    body = _unparsed_body(2999)
    client = _TrackingClient(
        {10: {"state": "OPEN", "title": "t", "body": body, "labels": []}}
    )
    store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
    monkeypatch.setattr(qmod, "_list_open_issues", lambda c: _open_issues_rows(client))
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda snap, idle, now: True)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=_JST)
    qmod.dispatch_one(now=now, client=client, store=store, skip_seed=True)
    snap = store.snapshot()
    assert len(snap.active_order) == 1
    assert snap.waiting_deps == ()
    plan = qmod.plan(store, client, now=now)
    details = [e.detail for e in plan.entries if e.issue == 10]
    assert any("without declaring them" in d for d in details)


def test_waiting_deps_label_follows_label_namespace(
    tmp_path, monkeypatch, issuesmith_config
):
    """Refs sumipan/nexus#9258 AC11."""
    import yaml

    from issuesmith import queue as qmod

    cfg_path = issuesmith_config
    payload = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    payload["label_namespace"] = "acme"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    _patch_paths(tmp_path, monkeypatch, cfg_path)
    store = _store(tmp_path)
    body = _deps_body(99)
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )
    store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
    monkeypatch.setattr(qmod, "_list_open_issues", lambda c: _open_issues_rows(client))
    now = datetime(2026, 9, 3, 12, 0, tzinfo=_JST)
    qmod.dispatch_one(now=now, client=client, store=store, skip_seed=True)
    assert any(
        upd[1] and "acme:waiting-deps" in upd[1] for upd in client.updates
    )


def test_dequeue_parked_request_removes_label(tmp_path, monkeypatch, issuesmith_config):
    """Refs sumipan/nexus#9258 AC12."""
    from issuesmith import queue as qmod

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    store.apply_waiting_deps(
        waiting_deps_transition(store.snapshot(), {rid: True}, now=_FIXED_NOW)
    )
    client = _TrackingClient(
        {10: {"state": "OPEN", "labels": [{"name": "issuesmith:waiting-deps"}]}}
    )
    monkeypatch.setattr(qmod, "get_forge", lambda repo=None: client)
    args = Namespace(
        queue_path=None,
        state_path=None,
        lock_path=None,
        request_id=rid,
        reason="manual",
    )
    monkeypatch.setattr(qmod, "QueueStore", lambda **kw: store)
    rc = qmod._cmd_dequeue(args)
    assert rc == 0
    snap = store.snapshot()
    assert snap.waiting_deps == ()
    assert (store.snapshot().request_meta.get(rid) or {}).get("outcome") == "dequeued"
    assert any(
        upd[2] and "issuesmith:waiting-deps" in upd[2] for upd in client.updates
    )


def test_parked_request_with_merged_resume_payload_is_restored(
    tmp_path, monkeypatch, issuesmith_config
):
    """Refs sumipan/nexus#9258 (resume requests are never kept parked)."""
    from issuesmith import queue as qmod
    from issuesmith.queue_store import ResumePayload

    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    store.apply_waiting_deps(
        waiting_deps_transition(store.snapshot(), {rid: True}, now=_FIXED_NOW)
    )
    merged = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["bob"],
        requested_at=_NOW,
        resume_payload=ResumePayload(
            from_step="p2", handler="develop", workflow="develop", force=False
        ),
    )
    assert merged.request_id == rid
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": _deps_body(99), "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )
    applied = qmod._sync_waiting_deps(store, client, now=_FIXED_NOW)
    assert [e.request_id for e in applied.restore] == [rid]
    snap = store.snapshot()
    assert rid in snap.active_order
    assert snap.waiting_deps == ()
