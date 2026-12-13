"""Tests for issuesmith.queue_store."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from issuesmith.queue_store import (
    QueueValidationError,
    validate_request_fields,
)
from tests import _queue_helpers as _helpers

nexus_config = _helpers.nexus_config

pytestmark = pytest.mark.usefixtures("nexus_config")

from tests._queue_helpers import _NOW, _store  # noqa: E402


class TestEnqueue:

    def test_enqueue_duplicate_merges(self, tmp_path):
        store = _store(tmp_path)
        r1 = store.enqueue(
            issue=100, phase="draft", source="test", actor_kind="human",
            priority="normal", requested_by=["alice"], requested_at=_NOW,
        )
        r2 = store.enqueue(
            issue=100, phase="draft", source="test2", actor_kind="human",
            priority="high", requested_by=["bob"], requested_at=_NOW,
        )
        assert r1.created is True
        assert r2.merged is True
        assert r1.request_id == r2.request_id

        snap = store.snapshot()
        assert len(snap.active_order) == 1
        eff = store.effective_request(snap, r1.request_id)
        assert "bob" in eff.requested_by
        assert eff.priority == "high"


    def test_enqueue_force_flag(self, tmp_path):
        store = _store(tmp_path)
        r = store.enqueue(
            issue=200, phase="merge", source="recovery", actor_kind="human",
            priority="high", requested_by=["admin"], requested_at=_NOW,
            force=True,
        )
        snap = store.snapshot()
        assert store.is_force(snap, r.request_id) is True


class TestSnapshot:
    def test_empty_snapshot(self, tmp_path):
        store = _store(tmp_path)
        snap = store.snapshot()
        assert snap.active_order == []
        assert snap.halt is False


class TestValidation:
    def test_invalid_issue(self):
        with pytest.raises(QueueValidationError):
            validate_request_fields(
                issue=0, phase="draft", source="s", actor_kind="human",
                priority="normal", requested_at=_NOW, requested_by=["a"],
            )

    def test_invalid_phase(self):
        with pytest.raises(QueueValidationError):
            validate_request_fields(
                issue=1, phase="invalid", source="s", actor_kind="human",
                priority="normal", requested_at=_NOW, requested_by=["a"],
            )

    def test_empty_requested_by(self):
        with pytest.raises(QueueValidationError):
            validate_request_fields(
                issue=1, phase="draft", source="s", actor_kind="human",
                priority="normal", requested_at=_NOW, requested_by=[],
            )

    def test_invalid_actor_kind(self):
        with pytest.raises(QueueValidationError):
            validate_request_fields(
                issue=1, phase="draft", source="s", actor_kind="bot",
                priority="normal", requested_at=_NOW, requested_by=["a"],
            )

    def test_naive_datetime_rejected(self):
        with pytest.raises(QueueValidationError, match="timezone"):
            validate_request_fields(
                issue=1, phase="draft", source="s", actor_kind="human",
                priority="normal", requested_at="2026-09-03T12:00:00", requested_by=["a"],
            )

    def test_unknown_fields_rejected(self):
        from issuesmith.queue_store import request_from_dict

        with pytest.raises(QueueValidationError, match="unknown fields"):
            request_from_dict(
                {
                    "request_id": "00000000-0000-4000-8000-000000000001",
                    "issue": 1,
                    "phase": "draft",
                    "source": "s",
                    "actor_kind": "human",
                    "priority": "normal",
                    "requested_at": _NOW,
                    "requested_by": ["a"],
                    "extra_field": "nope",
                }
            )


class TestSeedKey:
    def test_seed_key_idempotent(self, tmp_path):
        store = _store(tmp_path)
        r1 = store.enqueue(
            issue=10, phase="draft", source="seed", actor_kind="automation",
            priority="low", requested_by=["nq"], requested_at=_NOW,
            seed_key="nq:10:draft",
        )
        r2 = store.enqueue(
            issue=10, phase="draft", source="seed", actor_kind="automation",
            priority="low", requested_by=["nq"], requested_at=_NOW,
            seed_key="nq:10:draft",
        )
        assert r1.created is True
        assert r2.created is False
        snap = store.snapshot()
        assert len(snap.active_order) == 1


def _wait_reason_rows(queue_path: Path) -> list[dict]:
    import json

    rows: list[dict] = []
    if not queue_path.exists():
        return rows
    for line in queue_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        if data.get("event") == "queue_wait_reason":
            rows.append(data)
    return rows


def test_wait_reason_transitions_emit_restoreable_intervals(tmp_path):
    """Refs #8960 AC1 — reason changes and dispatch end produce three event rows."""
    from datetime import timezone

    from issuesmith.metrics_leadtime import (
        _dedupe_wait_reason_events,
        _load_wait_reason_events,
        _recorded_wait_seconds_by_reason,
    )

    store = _store(tmp_path)
    request_id = "00000000-0000-4000-8000-000000000001"
    store.enqueue(
        issue=42,
        phase="draft",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["tester"],
        request_id=request_id,
    )
    tz = ZoneInfo("Asia/Tokyo")
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    t_dup = datetime(2026, 1, 1, 10, 5, tzinfo=timezone.utc)
    t_pre = datetime(2026, 1, 1, 10, 10, tzinfo=timezone.utc)
    t_end = datetime(2026, 1, 1, 10, 20, tzinfo=timezone.utc)
    store.record_wait_reasons({request_id: (42, "slot_full")}, t0)
    store.record_wait_reasons({request_id: (42, "slot_full")}, t_dup)
    store.record_wait_reasons({request_id: (42, "precondition")}, t_pre)
    store.record_wait_reasons({request_id: (42, None)}, t_end)
    events = _wait_reason_rows(store.queue_path)
    assert len(events) == 3
    assert [e["reason"] for e in events] == ["slot_full", "precondition", None]
    deduped = _dedupe_wait_reason_events(_load_wait_reason_events(store.queue_path, tz))
    submitted = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    done = datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)
    by_reason = _recorded_wait_seconds_by_reason(
        deduped,
        issue=42,
        submitted=submitted,
        done_ts=done,
        wait_cap_sec=30 * 60,
    )
    assert by_reason["slot_full"] == pytest.approx(10 * 60)
    assert by_reason["precondition"] == pytest.approx(10 * 60)


def test_wait_reason_duplicate_ticks_do_not_append(tmp_path):
    """Refs #8960 AC2 — unchanged wait reason keeps the first observed_at in meta."""
    from datetime import timezone

    store = _store(tmp_path)
    request_id = "00000000-0000-4000-8000-000000000002"
    store.enqueue(
        issue=7,
        phase="draft",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["tester"],
        request_id=request_id,
    )
    first = datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)
    second = datetime(2026, 2, 1, 10, 5, tzinfo=timezone.utc)
    store.record_wait_reasons({request_id: (7, "slot_full")}, first)
    snap_after_first = store.snapshot()
    store.record_wait_reasons({request_id: (7, "slot_full")}, second)
    snap_after_second = store.snapshot()
    assert len(_wait_reason_rows(store.queue_path)) == 1
    meta = snap_after_second.request_meta[request_id]
    assert meta["wait_reason_observed_at"] == snap_after_first.request_meta[request_id][
        "wait_reason_observed_at"
    ]
