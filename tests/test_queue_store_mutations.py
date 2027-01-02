"""Behaviour tests for QueueStore state changes and resume payload parsing."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.queue_store import (
    QueueBlock,
    QueueStore,
    QueueValidationError,
    ResumePayload,
    parse_resume_payload,
    waiting_deps_transition,
)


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


def _enqueue(store: QueueStore, issue: int, by: str = "alice", **kw):
    return store.enqueue(
        issue=issue,
        phase=kw.pop("phase", _phase()),
        source="test",
        actor_kind="human",
        priority="normal",
        requested_by=[by],
        **kw,
    )


def test_enqueue_merges_same_issue_and_phase(store: QueueStore) -> None:
    first = _enqueue(store, 1, "alice")
    second = _enqueue(store, 1, "bob")
    assert first.created and not first.merged
    assert not second.created and second.merged
    assert second.request_id == first.request_id

    snap = store.snapshot()
    assert snap.active_order == [first.request_id]
    eff = store.effective_request(snap, first.request_id)
    assert eff is not None
    assert set(eff.requested_by) == {"alice", "bob"}


def test_snapshot_with_unreadable_line_warns_once_and_prints_nothing(
    store: QueueStore, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _enqueue(store, 1)
    second = _enqueue(store, 2)
    lines = store.queue_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    store.queue_path.write_text("\n".join([lines[0], "{bad", lines[1]]) + "\n", encoding="utf-8")
    capsys.readouterr()
    with caplog.at_level("WARNING"):
        snap = store.snapshot()
    assert set(snap.active_order) == {first.request_id, second.request_id}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert capsys.readouterr().err == ""


def test_enqueue_merges_into_waiting_deps_request(store: QueueStore) -> None:
    first = _enqueue(store, 1, "alice")
    rid = first.request_id
    snap = store.snapshot()
    store.apply_waiting_deps(
        waiting_deps_transition(snap, {rid: True}, now=datetime.now(timezone.utc))
    )
    assert store.snapshot().active_order == []

    again = _enqueue(store, 1, "bob")
    assert again.merged and again.waiting_deps
    assert again.request_id == rid
    snap = store.snapshot()
    assert list(snap.requests) == [rid]
    eff = store.effective_request(snap, rid)
    assert eff is not None and "bob" in eff.requested_by


def test_prune_archives_stale_phase_request(store: QueueStore, tmp_path: Path) -> None:
    good = _enqueue(store, 1)
    stale = {
        "request_id": "11111111-1111-4111-8111-111111111111",
        "issue": 2,
        "phase": _unknown_phase(),
        "source": "test",
        "actor_kind": "human",
        "priority": "normal",
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "requested_by": ["alice"],
    }
    stale_line = json.dumps(stale) + "\n"
    with open(store.queue_path, "a", encoding="utf-8") as fh:
        fh.write(stale_line)
    before = store.queue_path.read_text()
    files_before = set(tmp_path.iterdir())

    assert store.prune_unknown_phase_requests(dry_run=True) == [
        (stale["request_id"], stale["phase"])
    ]
    assert store.queue_path.read_text() == before
    assert set(tmp_path.iterdir()) == files_before

    pruned = store.prune_unknown_phase_requests()
    assert pruned == [(stale["request_id"], stale["phase"])]
    remaining = store.queue_path.read_text()
    assert stale_line not in remaining
    assert good.request_id in remaining
    archives = [
        p for p in set(tmp_path.iterdir()) - files_before if p != store.queue_path
    ]
    assert len(archives) == 1
    assert stale_line in archives[0].read_text()


def test_drop_stopped_issue_only_affects_that_issue(store: QueueStore) -> None:
    a = _enqueue(store, 1).request_id
    b = _enqueue(store, 2).request_id
    store.add_in_flight(1, "engine")
    store.add_in_flight(2, "engine")

    dropped = store.drop_stopped_issue(1, "stopped: manual")
    assert dropped == [a]

    snap = store.snapshot()
    assert [e["issue"] for e in snap.in_flight] == [2]
    assert snap.active_order == [b]
    assert snap.request_meta[a]["outcome"] == "dequeued"
    assert "outcome" not in snap.request_meta.get(b, {})


def test_complete_marks_done_once(store: QueueStore) -> None:
    rid = _enqueue(store, 1).request_id
    store.complete(rid, "done")
    snap = store.snapshot()
    assert rid in snap.completed_request_ids
    assert rid not in snap.active_order
    assert snap.request_meta[rid]["outcome"] == "done"

    store.complete(rid, "done")
    assert store.snapshot().completed_request_ids.count(rid) == 1


def test_replace_order_validates_revision_and_ids(store: QueueStore) -> None:
    a = _enqueue(store, 1).request_id
    b = _enqueue(store, 2).request_id
    rev = store.snapshot().revision

    assert store.replace_order(rev + 5, [b, a]) is False
    assert store.snapshot().active_order == [a, b]
    assert store.replace_order(rev, [a]) is False
    assert store.replace_order(rev, [b, a]) is True
    assert store.snapshot().active_order == [b, a]


def test_replace_order_rejects_unknown_request_id(store: QueueStore) -> None:
    a = _enqueue(store, 1).request_id
    rev = store.snapshot().revision
    assert store.replace_order(rev, [a, "unknown-request-id"]) is False


def test_replace_order_accepts_queued_id_missing_from_stored_order(store: QueueStore) -> None:
    a = _enqueue(store, 1).request_id
    b = _enqueue(store, 2).request_id
    with store.lock():
        state = store._load_state_unlocked()
        state["active_order"] = [a]
        store._save_state_unlocked(state)
    rev = store.snapshot().revision
    assert store.replace_order(rev, [b, a]) is True
    assert store.snapshot().active_order == [b, a]


def test_rejected_order_leaves_state_unchanged(store: QueueStore) -> None:
    a = _enqueue(store, 1).request_id
    before = store.snapshot()
    assert store.replace_order(before.revision, [a, "unknown-request-id"]) is False
    after = store.snapshot()
    assert after.active_order == before.active_order
    assert after.revision == before.revision


def test_remove_blocks_by_kind(store: QueueStore) -> None:
    store.add_block(QueueBlock("all", "kind-a", "r", None, "tester"))
    store.add_block(QueueBlock("all", "kind-b", "r", None, "tester"))
    assert store.remove_blocks(kind="kind-a") == 1
    assert [b.kind for b in store.snapshot().blocks] == ["kind-b"]
    assert store.remove_blocks(kind="kind-a") == 0


def _payload(**overrides):
    raw = {"from_step": "s", "handler": "h", "workflow": "w", "force": False}
    raw.update(overrides)
    return {"resume_payload": raw}


def test_parse_resume_payload_valid() -> None:
    got = parse_resume_payload(_payload(force=True, mark_done=["x", "y"]))
    assert got == ResumePayload("s", "h", "w", True, ("x", "y"))


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"resume_payload": "nope"},
        _payload(from_step=""),
        _payload(handler=""),
        _payload(workflow=""),
        _payload(force="yes"),
        _payload(mark_done="x"),
        _payload(mark_done=[1]),
    ],
)
def test_parse_resume_payload_rejects_malformed(entry) -> None:
    with pytest.raises(QueueValidationError):
        parse_resume_payload(entry)


def test_merge_observe_ledger_touches_only_observe_fields(store: QueueStore) -> None:
    rid = _enqueue(store, 1).request_id
    store.add_block(QueueBlock("all", "kind-a", "r", None, "tester"))
    store.merge_observe_ledger(
        watch_since="t0",
        seen_add=("a", "b"),
        reopened_add=("r1",),
        unstarted_set=(("u1", "ts1"), ("u2", "ts2")),
    )
    before = store.snapshot()
    store.merge_observe_ledger(
        watch_since="t1",
        seen_add=("c",),
        seen_remove=("a",),
        reopened_add=("r2",),
        unstarted_set=(("u3", "ts3"),),
        unstarted_remove=("u1",),
    )
    snap = store.snapshot()
    assert snap.observe_failure_watch_since == "t1"
    assert snap.observe_failure_seen == ("b", "c")
    assert snap.observe_reopened == ("r1", "r2")
    assert dict(snap.observe_unstarted_first_seen) == {"u2": "ts2", "u3": "ts3"}
    assert snap.active_order == before.active_order == [rid]
    assert snap.requests == before.requests
    assert snap.blocks == before.blocks and len(snap.blocks) == 1


def test_merge_observe_ledger_without_arguments_is_noop(store: QueueStore) -> None:
    _enqueue(store, 1)
    store.merge_observe_ledger(seen_add=("a",))
    before = store.state_path.read_bytes()
    store.merge_observe_ledger()
    assert store.state_path.read_bytes() == before


def test_enqueue_merge_combines_resume_payload_and_force(store: QueueStore) -> None:
    def payload(*done: str) -> ResumePayload:
        return ResumePayload("s", "h", "w", False, tuple(done))

    rid = _enqueue(store, 1, resume_payload=payload("x")).request_id
    again = _enqueue(store, 1, "bob", resume_payload=payload("x", "y"), force=True)
    assert again.merged and again.request_id == rid

    snap = store.snapshot()
    assert store.is_force(snap, rid)
    assert snap.request_meta[rid]["priority"] == "high"
    assert parse_resume_payload(snap.request_meta[rid]).mark_done == ("x", "y")


def test_enqueue_with_seed_key_is_not_repeated(store: QueueStore) -> None:
    first = _enqueue(store, 1, seed_key="seed-1")
    again = _enqueue(store, 1, seed_key="seed-1")
    assert first.created and not again.created
    assert list(store.snapshot().requests) == [first.request_id]


def test_forget_observe_andons_makes_ids_new_again(store: QueueStore) -> None:
    store.sync_observe_andons({"a", "b"})
    store.forget_observe_andons(set())
    store.forget_observe_andons({"a"})
    new_ids, resolved = store.sync_observe_andons({"a", "b"})
    assert new_ids == {"a"}
    assert resolved == set()


def test_guard_commented_add_and_unstarted_remove(store: QueueStore) -> None:
    store.merge_observe_ledger(guard_commented_add=("u1", "u2"))
    assert store.snapshot().observe_guard_commented == ("u1", "u2")
    store.merge_observe_ledger(unstarted_remove=("u1",))
    assert store.snapshot().observe_guard_commented == ("u2",)
