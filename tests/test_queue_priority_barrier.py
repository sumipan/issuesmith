"""Priority barrier: low waits only while a dispatchable high request is ahead (#8507)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from issuesmith.config import get_config
from issuesmith.queue import plan
from issuesmith.queue_store import QueueStore
from tests._queue_helpers import _VALID_BODY, _ProdShapeClient

_JST = ZoneInfo("Asia/Tokyo")
_PLAN_NOW = datetime(2026, 11, 9, 12, 0, tzinfo=_JST)
_NOW = _PLAN_NOW.astimezone(timezone.utc).isoformat()


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )


_BODY_WITH_OPEN_DEP = (
    _VALID_BODY
    + "\n## Dependencies\n\n"
    + "| # | Issue |\n"
    + "| --- | --- |\n"
    + "| 1 | #99 |\n"
)


def _client_for_issues(
    *issue_numbers: int,
    high_body: str | None = None,
) -> _ProdShapeClient:
    high_body = high_body if high_body is not None else _BODY_WITH_OPEN_DEP
    issues = {
        n: {
            "state": "OPEN",
            "title": "t",
            "body": high_body if n == 100 else _VALID_BODY,
            "labels": [],
        }
        for n in issue_numbers
    }
    rows = [
        {
            "number": n,
            "title": "t",
            "state": "open",
            "body": high_body if n == 100 else _VALID_BODY,
            "labels": [],
        }
        for n in issue_numbers
    ]
    return _ProdShapeClient(issues=issues, open_issue_rows=rows)


def _patch_gates(monkeypatch, qmod):
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda *a, **k: True)
    monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])


def _enqueue_high_low_with_open_body_dep(store: QueueStore) -> tuple[str, str]:
    high = store.enqueue(
        issue=100,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    low = store.enqueue(
        issue=200,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="low",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    return high.request_id, low.request_id


def test_issue_8507_low_dispatches_when_high_waits_on_precondition(
    tmp_path, monkeypatch,
):
    """#8507 AC1: low may dispatch while high waits on precondition."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    high_rid, low_rid = _enqueue_high_low_with_open_body_dep(store)
    client = _client_for_issues(99, 100, 200)
    _patch_gates(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_PLAN_NOW)
    by_id = {e.request_id: e for e in queue_plan.entries}
    high_entry = by_id[high_rid]
    assert high_entry.decision == "wait"
    assert high_entry.reason == "precondition"
    low_entry = by_id[low_rid]
    assert low_entry.decision == "dispatch"
    assert low_entry.reason == "ok"


def test_low_waits_when_high_is_dispatchable(tmp_path, monkeypatch):
    """#8507 AC2: low waits on priority_barrier while a dispatchable high exists."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    high_rid, low_rid = _enqueue_high_low_with_open_body_dep(store)
    client = _client_for_issues(100, 200, high_body=_VALID_BODY)
    _patch_gates(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_PLAN_NOW)
    by_id = {e.request_id: e for e in queue_plan.entries}
    low_entry = by_id[low_rid]
    assert low_entry.decision == "wait"
    assert low_entry.reason == "priority_barrier"
    assert low_entry.detail == "waiting high: #100"
    high_entry = by_id[high_rid]
    assert high_entry.decision == "dispatch"
    assert high_entry.reason == "ok"


def test_low_waits_when_high_waits_for_slot(tmp_path, monkeypatch):
    """#8507 AC3: low waits when high is blocked on slot_full."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    high_rid, low_rid = _enqueue_high_low_with_open_body_dep(store)
    client = _client_for_issues(100, 200, high_body=_VALID_BODY)
    _patch_gates(monkeypatch, qmod)

    engine = qmod._resolve_engine("draft")
    limit = get_config().concurrency.limit(engine)
    for i in range(limit):
        store.add_in_flight(9000 + i, engine, role="design", phase="draft")

    queue_plan = plan(store, client, now=_PLAN_NOW)
    by_id = {e.request_id: e for e in queue_plan.entries}
    high_entry = by_id[high_rid]
    assert high_entry.decision == "wait"
    assert high_entry.reason == "slot_full"
    low_entry = by_id[low_rid]
    assert low_entry.decision == "wait"
    assert low_entry.reason == "priority_barrier"
    assert low_entry.detail == "waiting high: #100"


def test_low_dispatches_when_high_is_phase_blocked(tmp_path, monkeypatch):
    """#8507 AC4: low draft may dispatch while high develop is phase-blocked."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    high = store.enqueue(
        issue=100,
        phase="develop",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    store.set_halt(True, "x", scope="phase:develop", event="test")
    low = store.enqueue(
        issue=200,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="low",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    client = _client_for_issues(100, 200, high_body=_VALID_BODY)
    _patch_gates(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_PLAN_NOW)
    by_id = {e.request_id: e for e in queue_plan.entries}
    high_entry = by_id[high.request_id]
    assert high_entry.decision == "wait"
    assert high_entry.reason == "halt"
    low_entry = by_id[low.request_id]
    assert low_entry.decision == "dispatch"
    assert low_entry.reason == "ok"


def test_low_enqueued_before_high_still_waits(tmp_path, monkeypatch):
    """#8507 AC5: active_order order does not bypass priority_barrier for low."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    low = store.enqueue(
        issue=200,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="low",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    high = store.enqueue(
        issue=100,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    client = _client_for_issues(100, 200, high_body=_VALID_BODY)
    _patch_gates(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_PLAN_NOW)
    by_id = {e.request_id: e for e in queue_plan.entries}
    low_entry = by_id[low.request_id]
    assert low_entry.decision == "wait"
    assert low_entry.reason == "priority_barrier"
    assert low_entry.detail == "waiting high: #100"
    high_entry = by_id[high.request_id]
    assert high_entry.decision == "dispatch"
    assert high_entry.reason == "ok"
