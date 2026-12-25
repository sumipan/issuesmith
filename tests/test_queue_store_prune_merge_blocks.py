"""Behaviour tests for stale-phase pruning, waiting/active merges, field
validation, block expiry and scope, milestone chains and broken queue lines.

Block expiry uses far-past and far-future dates so results do not depend on
the real clock.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from issuesmith.config import get_config
from issuesmith.queue_store import (
    ACTOR_KINDS,
    PRIORITIES,
    QueueBlock,
    QueueStore,
    QueueValidationError,
    ResumePayload,
    validate_request_fields,
    waiting_deps_transition,
)

PAST = "2000-01-01T00:00:00+00:00"
FUTURE = "2999-01-01T00:00:00+00:00"


@pytest.fixture
def store(tmp_config: Path, tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "queue.lock",
    )


def _phase() -> str:
    return get_config().phases[0].name


def _unknown_phase() -> str:
    names = {p.name for p in get_config().phases}
    name = "unconfigured-phase"
    while name in names:
        name += "x"
    return name


def _enqueue(store: QueueStore, issue: int, by: str = "alice", **kw: Any):
    kw.setdefault("priority", "normal")
    return store.enqueue(
        issue=issue,
        phase=_phase(),
        source="test",
        actor_kind=ACTOR_KINDS[0],
        requested_by=[by],
        **kw,
    )


def _make_stale(store: QueueStore, request_id: str) -> str:
    """Rewrite the queue line of ``request_id`` to an unconfigured phase."""
    stale = _unknown_phase()
    out = []
    for raw in store.queue_path.read_text().splitlines():
        data = json.loads(raw)
        if data.get("request_id") == request_id:
            data["phase"] = stale
            raw = json.dumps(data)
        out.append(raw)
    store.queue_path.write_text("\n".join(out) + "\n")
    return stale


def _park(store: QueueStore, rid: str) -> None:
    store.apply_waiting_deps(
        waiting_deps_transition(
            store.snapshot(), {rid: True}, now=datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    )


def _block(scope: str = "all", until: str | None = None, reason: str = "r") -> QueueBlock:
    return QueueBlock(scope=scope, kind="maint", reason=reason, until=until, set_by="tester")


# 1. prune_unknown_phase_requests protection and dry run


def test_prune_keeps_stale_requests_that_are_active_waiting_or_in_flight(
    store: QueueStore,
) -> None:
    active = _enqueue(store, 1).request_id
    waiting = _enqueue(store, 2).request_id
    _park(store, waiting)
    flying = _enqueue(store, 3).request_id
    store.complete(flying, "done")
    store.add_in_flight(3, "engine")
    for rid in (active, waiting, flying):
        _make_stale(store, rid)
    before = store.queue_path.read_text()

    assert store.prune_unknown_phase_requests() == []
    assert store.queue_path.read_text() == before
    assert not list(store.queue_path.parent.glob("*.pruned.jsonl"))


def test_prune_dry_run_lists_unprotected_stale_requests_without_changes(
    store: QueueStore,
) -> None:
    keep = _enqueue(store, 1).request_id
    a = _enqueue(store, 2).request_id
    b = _enqueue(store, 3).request_id
    store.complete(a, "done")
    store.complete(b, "done")
    stale = _make_stale(store, a)
    _make_stale(store, b)
    _make_stale(store, keep)
    before = store.queue_path.read_text()

    result = store.prune_unknown_phase_requests(dry_run=True)

    assert sorted(result) == sorted([(a, stale), (b, stale)])
    assert store.queue_path.read_text() == before
    assert not list(store.queue_path.parent.glob("*.pruned.jsonl"))


# 2. merges


def test_enqueue_into_waiting_request_merges_priority_requesters_force_and_resume(
    store: QueueStore,
) -> None:
    low, normal, high = (PRIORITIES[-1], PRIORITIES[1], PRIORITIES[0])
    rid = _enqueue(store, 1, "alice", priority=low).request_id
    _park(store, rid)

    second = _enqueue(store, 1, "bob", priority=normal)
    assert second.request_id == rid and second.merged and second.waiting_deps
    snap = store.snapshot()
    eff = store.effective_request(snap, rid)
    assert eff is not None and eff.priority == normal
    assert set(eff.requested_by) == {"alice", "bob"}
    assert not store.is_force(snap, rid)

    third = _enqueue(store, 1, "carol", priority=low, force=True)
    assert third.request_id == rid
    snap = store.snapshot()
    eff = store.effective_request(snap, rid)
    assert eff is not None and eff.priority == normal
    assert set(eff.requested_by) == {"alice", "bob", "carol"}
    assert store.is_force(snap, rid)
    assert len(snap.waiting_deps) == 1

    _enqueue(
        store, 1, "dave", priority=low,
        resume_payload=ResumePayload("s1", "h", "w", force=True, mark_done=("a",)),
    )
    _enqueue(
        store, 1, "erin", priority=low,
        resume_payload=ResumePayload("s2", "h", "w", force=False, mark_done=("a", "b")),
    )
    snap = store.snapshot()
    eff = store.effective_request(snap, rid)
    assert eff is not None and eff.priority == high
    payload = snap.request_meta[rid]["resume_payload"]
    assert payload["force"] is True
    assert payload["mark_done"] == ["a", "b"]
    assert payload["from_step"] == "s2"


def test_enqueue_into_active_request_merges_second_resume_payload(
    store: QueueStore,
) -> None:
    rid = _enqueue(store, 1, priority=PRIORITIES[-1]).request_id
    _enqueue(
        store, 1, "bob",
        resume_payload=ResumePayload("s1", "h", "w", force=True, mark_done=("a",)),
    )
    result = _enqueue(
        store, 1, "carol",
        resume_payload=ResumePayload("s2", "h", "w", force=False, mark_done=("b",)),
    )
    assert result.merged and result.request_id == rid

    snap = store.snapshot()
    payload = snap.request_meta[rid]["resume_payload"]
    assert payload["force"] is True
    assert payload["mark_done"] == ["a", "b"]
    eff = store.effective_request(snap, rid)
    assert eff is not None and eff.priority == PRIORITIES[0]


# 3. validate_request_fields


def _fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "issue": 1,
        "phase": _phase(),
        "source": "test",
        "actor_kind": ACTOR_KINDS[0],
        "priority": PRIORITIES[0],
        "requested_at": FUTURE,
        "requested_by": ["alice"],
    }
    base.update(over)
    return base


@pytest.mark.parametrize(
    ("field", "over"),
    [
        ("issue", {"issue": 0}),
        ("issue", {"issue": -3}),
        ("issue", {"issue": True}),
        ("phase", {"phase": "no-such-phase-name"}),
        ("actor_kind", {"actor_kind": "robot-overlord"}),
        ("priority", {"priority": "urgent-ish"}),
        ("source", {"source": "  "}),
        ("requested_by", {"requested_by": []}),
        ("requested_by", {"requested_by": ["alice", " "]}),
        ("requested_at", {"requested_at": "yesterday"}),
        ("requested_at", {"requested_at": "2000-01-01T00:00:00"}),
        ("request_id", {"request_id": "not-a-uuid"}),
        ("fields", {"extra": {"surprise": 1}}),
    ],
)
def test_validate_request_fields_rejects_bad_value_naming_field(
    tmp_config: Path, field: str, over: dict[str, Any]
) -> None:
    validate_request_fields(**_fields())
    with pytest.raises(QueueValidationError) as exc:
        validate_request_fields(**_fields(**over))
    assert field in str(exc.value)


# 4. blocks


def test_add_block_accepts_aware_until_and_rejects_bad_until(store: QueueStore) -> None:
    assert store.add_block(_block(until=FUTURE)) is True
    for bad in ("tomorrow", "2999-01-01T00:00:00"):
        with pytest.raises(QueueValidationError):
            store.add_block(_block(scope="phase:" + _phase(), until=bad))
    assert len(store.snapshot().blocks) == 1


@pytest.mark.parametrize(
    "scope",
    ["phase:no-such-phase-name", "repo:not-a-repo", "repo:a/b/c", "team:x", ""],
)
def test_add_block_rejects_invalid_scope(store: QueueStore, scope: str) -> None:
    with pytest.raises(QueueValidationError):
        store.add_block(_block(scope=scope))
    assert store.snapshot().blocks == ()


def test_add_block_accepts_valid_scopes(store: QueueStore) -> None:
    for scope in ("all", f"phase:{_phase()}", "repo:owner/name"):
        store.add_block(_block(scope=scope))
    assert {b.scope for b in store.snapshot().blocks} == {
        "all",
        f"phase:{_phase()}",
        "repo:owner/name",
    }


def test_snapshot_ignores_expired_block_and_shows_future_block(store: QueueStore) -> None:
    store.add_block(_block(until=PAST))
    snap = store.snapshot()
    assert snap.blocks == () and snap.halt is False

    store.add_block(_block(scope="repo:owner/name", until=FUTURE))
    snap = store.snapshot()
    assert [b.scope for b in snap.blocks] == ["repo:owner/name"]
    assert snap.halt is True


def test_add_block_same_scope_and_kind_replaces_reason(store: QueueStore) -> None:
    assert store.add_block(_block(reason="first")) is True
    assert store.add_block(_block(reason="second")) is True
    assert store.add_block(_block(reason="second")) is False
    snap = store.snapshot()
    assert [b.reason for b in snap.blocks] == ["second"]
    assert snap.halt_reason == "second"


# 5. milestone chains


def test_prune_milestone_chains_removes_closed_parents_ascending(store: QueueStore) -> None:
    store.update_milestone_chain(30, {"stage": "active", "closed_parent": True})
    store.update_milestone_chain(5, {"stage": "active", "closed_parent": True})
    store.update_milestone_chain(7, {"stage": "active"})

    assert store.prune_milestone_chains(dry_run=True) == [5, 30]
    assert store.get_milestone_chain(5) and store.get_milestone_chain(30)

    assert store.prune_milestone_chains() == [5, 30]
    assert store.get_milestone_chain(5) == {}
    assert store.get_milestone_chain(30) == {}
    assert store.get_milestone_chain(7)["stage"] == "active"
    assert store.prune_milestone_chains() == []


def test_resume_milestone_chain_restores_stage_or_defaults_to_active(
    store: QueueStore,
) -> None:
    store.update_milestone_chain(
        1, {"stage": "halted", "stage_before_halt": "review", "halted_reason": "x"}
    )
    store.update_milestone_chain(2, {"stage": "halted", "halted_reason": "y"})
    store.update_milestone_chain(3, {"stage": "active"})

    assert store.resume_milestone_chain(1) is True
    chain = store.get_milestone_chain(1)
    assert chain["stage"] == "review"
    assert "halted_reason" not in chain and "stage_before_halt" not in chain

    assert store.resume_milestone_chain(2) is True
    assert store.get_milestone_chain(2)["stage"] == "active"

    assert store.resume_milestone_chain(3) is False
    assert store.get_milestone_chain(3)["stage"] == "active"
    assert store.resume_milestone_chain(99) is False
    assert store.get_milestone_chain(99) == {}


# 6. broken queue lines


def test_snapshot_skips_broken_lines_and_prune_keeps_them(store: QueueStore) -> None:
    first = _enqueue(store, 1).request_id
    bad = {
        "request_id": "11111111-1111-4111-8111-111111111111",
        "issue": 2,
        "phase": _phase(),
        "source": "test",
        "actor_kind": ACTOR_KINDS[0],
        "priority": "urgent-ish",
        "requested_at": FUTURE,
        "requested_by": ["alice"],
    }
    with open(store.queue_path, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
        fh.write("[1, 2, 3]\n")
        fh.write(json.dumps(bad) + "\n")
    second = _enqueue(store, 4).request_id
    before = store.queue_path.read_text()

    snap = store.snapshot()
    assert set(snap.requests) == {first, second}
    assert snap.active_order == [first, second]

    assert store.prune_unknown_phase_requests() == []
    assert store.queue_path.read_text() == before
