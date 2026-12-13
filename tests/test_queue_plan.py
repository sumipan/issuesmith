"""Tests for queue plan(), apply(), and status --json (#5689)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from issuesmith.queue import (
    QueuePlan,
    apply,
    plan,
)
from issuesmith.queue_store import QueueStore
from tests._queue_helpers import _VALID_BODY, _ProdShapeClient

_JST = ZoneInfo("Asia/Tokyo")
_FIXED_NOW = datetime(2026, 9, 3, 12, 0, tzinfo=_JST)
_NOW = _FIXED_NOW.isoformat()


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )


def _ready_client(issue: int) -> _ProdShapeClient:
    return _ProdShapeClient(
        issues={
            issue: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            }
        },
        open_issue_rows=[
            {
                "number": issue,
                "title": "t",
                "state": "open",
                "body": _VALID_BODY,
                "labels": [],
            }
        ],
    )


def _patch_dispatch_gates(monkeypatch, qmod):
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda *a, **k: True)
    monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])


def _patch_single_tick_plan(monkeypatch, qmod):
    """One dispatch per tick via max_dispatch_reached, not engine slot_full."""
    from dataclasses import replace

    from issuesmith.config import ConcurrencyConfig, get_config

    monkeypatch.setattr(qmod, "_serial_concurrency", lambda: True)
    cfg = get_config()
    loose = ConcurrencyConfig(default=8, per_engine={}, max_dispatch_per_tick=1)
    patched = replace(cfg, concurrency=loose)
    monkeypatch.setattr(qmod, "get_config", lambda: patched)


def test_plan_api_brake_returns_all_entries_without_forge_reads(tmp_path, monkeypatch):
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    for issue in (10, 20):
        store.enqueue(
            issue=issue,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="normal",
            requested_by=["alice"],
            requested_at=_NOW,
        )

    class NoReadClient:
        def __getattr__(self, name):
            raise AssertionError(f"unexpected Forge read: {name}")

    monkeypatch.setattr(
        qmod,
        "_github_api_brake_reason",
        lambda now: "github_api_low (remaining=10, reset=13:00)",
    )
    queue_plan = plan(
        store,
        NoReadClient(),
        now=_FIXED_NOW,
    )

    assert [entry.issue for entry in queue_plan.entries] == [10, 20]
    assert all(entry.decision == "wait" for entry in queue_plan.entries)
    assert all(entry.reason == "api_brake" for entry in queue_plan.entries)


def test_apply_stale_plan_has_no_side_effects(tmp_path, monkeypatch):
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    client = _ready_client(10)
    _patch_dispatch_gates(monkeypatch, qmod)
    now = _FIXED_NOW
    queue_plan = plan(store, client, now=now)
    store.enqueue(
        issue=11,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    started = apply(store, client, queue_plan)
    assert started == []
    assert not client.updates
    assert len(store.snapshot().active_order) == 2


def test_global_pipeline_not_idle_on_all_entries(tmp_path, monkeypatch):
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    client = _ready_client(10)
    monkeypatch.setattr(qmod, "_dispatch_pipeline_ready", lambda *a, **k: False)
    now = _FIXED_NOW
    queue_plan = plan(store, client, now=now)
    assert len(queue_plan.entries) == 1
    assert queue_plan.entries[0].reason == "pipeline_not_idle"


def test_empty_plan_apply(tmp_path):
    store = _store(tmp_path)
    client = _ready_client(10)
    started = apply(store, client, QueuePlan(revision=0, entries=(), halt=False))
    assert started == []


def test_plan_dispatches_high_before_earlier_normal(tmp_path, monkeypatch):
    """Refs sumipan/nexus#9057 — plan() dispatches high before earlier normal when slot is 1."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    store.enqueue(
        issue=1,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    store.enqueue(
        issue=2,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    client = _ProdShapeClient(
        issues={
            1: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
            2: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
        },
        open_issue_rows=[
            {"number": 1, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
            {"number": 2, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
        ],
    )
    _patch_dispatch_gates(monkeypatch, qmod)
    _patch_single_tick_plan(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_FIXED_NOW)
    by_issue = {entry.issue: entry for entry in queue_plan.entries}
    assert by_issue[2].decision == "dispatch"
    assert by_issue[2].reason == "ok"
    assert by_issue[1].decision == "wait"
    assert by_issue[1].reason == "max_dispatch_reached"


def test_plan_keeps_fifo_within_same_priority(tmp_path, monkeypatch):
    """Refs sumipan/nexus#9057 — plan() preserves enqueue order within the same priority."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    store.enqueue(
        issue=1,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    store.enqueue(
        issue=2,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    client = _ProdShapeClient(
        issues={
            1: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
            2: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
        },
        open_issue_rows=[
            {"number": 1, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
            {"number": 2, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
        ],
    )
    _patch_dispatch_gates(monkeypatch, qmod)
    _patch_single_tick_plan(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_FIXED_NOW)
    by_issue = {entry.issue: entry for entry in queue_plan.entries}
    assert by_issue[1].decision == "dispatch"
    assert by_issue[1].reason == "ok"
    assert by_issue[2].decision == "wait"
    assert by_issue[2].reason == "max_dispatch_reached"


_BODY_WITH_OPEN_DEP = (
    _VALID_BODY
    + "\n## Dependencies\n\n"
    + "| # | Issue |\n"
    + "| --- | --- |\n"
    + "| 1 | #99 |\n"
)


def test_plan_dispatch_develop_when_record_shows_draft_done(tmp_path, monkeypatch):
    """Refs #9446 — develop dispatches from record without done label on the Issue."""
    from issuesmith import queue as qmod
    from issuesmith.config import reset_config_cache
    from tests.conftest import _write_nexus_config

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
    reset_config_cache()

    store = _store(tmp_path)
    store.set_issue_phases(10, {"draft": "done"})
    store.enqueue(
        issue=10,
        phase="develop",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    client = _ready_client(10)
    _patch_dispatch_gates(monkeypatch, qmod)
    queue_plan = plan(store, client, now=_FIXED_NOW)
    assert len(queue_plan.entries) == 1
    assert queue_plan.entries[0].decision == "dispatch"
    assert queue_plan.entries[0].reason == "ok"


def test_plan_waits_when_record_empty_but_label_shows_draft_done(tmp_path, monkeypatch):
    """Refs #9446 — empty record ignores misleading done label on the Issue."""
    from issuesmith import queue as qmod
    from issuesmith.config import get_config, reset_config_cache
    from tests.conftest import _write_nexus_config

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
    reset_config_cache()

    done = get_config().phase_labels("draft")[2]
    store = _store(tmp_path)
    store.set_issue_phases(10, {})
    store.enqueue(
        issue=10,
        phase="develop",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    issue = {
        "state": "OPEN",
        "title": "t",
        "body": _VALID_BODY,
        "labels": [{"name": done}],
    }
    client = _ProdShapeClient(
        issues={10: issue},
        open_issue_rows=[{**issue, "number": 10, "state": "open", "labels": [done]}],
    )
    _patch_dispatch_gates(monkeypatch, qmod)
    ok, detail = qmod.phase_preconditions("develop", issue, client, 10, recorded={})
    assert ok is False
    assert "draft-done" in detail


def test_plan_waits_develop_when_record_draft_done_and_scope_milestone(tmp_path, monkeypatch):
    """Refs #9446 AC3 — scope:milestone excludes develop even when the record shows draft done."""
    from issuesmith import queue as qmod
    from issuesmith.config import reset_config_cache
    from tests.conftest import _write_nexus_config

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
    reset_config_cache()

    store = _store(tmp_path)
    store.set_issue_phases(10, {"draft": "done"})
    store.enqueue(
        issue=10,
        phase="develop",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    issue = {
        "state": "OPEN",
        "title": "t",
        "body": _VALID_BODY,
        "labels": [{"name": "scope:milestone"}],
    }
    client = _ProdShapeClient(
        issues={10: issue},
        open_issue_rows=[
            {**issue, "number": 10, "state": "open", "labels": ["scope:milestone"]}
        ],
    )
    _patch_dispatch_gates(monkeypatch, qmod)
    queue_plan = plan(store, client, now=_FIXED_NOW)
    assert len(queue_plan.entries) == 1
    assert queue_plan.entries[0].decision == "wait"
    assert "milestone" in queue_plan.entries[0].detail.lower()


def test_plan_advance_when_predicate_labels_from_record_not_issue(tmp_path, monkeypatch):
    """Refs #9446 AC4 — advance_when sees projected labels from the record, not stray Issue labels."""
    from dataclasses import replace

    from issuesmith import queue as qmod
    from issuesmith.config import get_config, reset_config_cache
    from issuesmith.preconditions import PRECONDITION_REGISTRY
    from tests.conftest import _write_nexus_config

    cap_name = "_capture_ctx_labels_9446"
    captured: list[set[str]] = []

    def _capture(ctx, _config):
        captured.append(set(ctx.labels))
        return True, "ok"

    PRECONDITION_REGISTRY[cap_name] = _capture
    try:
        monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
        reset_config_cache()
        cfg = get_config()
        ns = cfg.label_namespace
        merge_ready = cfg.phase_labels("merge")[0]
        merge_ph = cfg.phase("merge")
        patched_merge = replace(
            merge_ph,
            advance_when=(cap_name,) + merge_ph.advance_when,
        )
        patched_phases = tuple(
            patched_merge if ph.name == "merge" else ph for ph in cfg.phases
        )
        patched_cfg = replace(cfg, phases=patched_phases)
        monkeypatch.setattr(qmod, "get_config", lambda: patched_cfg)
        recorded = {"draft": "done", "develop": "running"}
        issue = {
            "state": "OPEN",
            "title": "t",
            "body": _VALID_BODY,
            "labels": [{"name": merge_ready}],
        }
        client = _ProdShapeClient(issues={10: issue}, open_issue_rows=[])
        qmod.phase_preconditions("merge", issue, client, 10, recorded=recorded)
        assert captured
        labels = captured[-1]
        assert f"{ns}:develop-running" in labels
        assert merge_ready not in labels
    finally:
        PRECONDITION_REGISTRY.pop(cap_name, None)


def test_plan_waiting_high_does_not_block_normal(tmp_path, monkeypatch):
    """Refs sumipan/nexus#9057 — precondition-blocked high does not block normal dispatch."""
    from issuesmith import queue as qmod

    store = _store(tmp_path)
    store.enqueue(
        issue=1,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["alice"],
        requested_at=_NOW,
    )
    store.enqueue(
        issue=2,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["bob"],
        requested_at=_NOW,
    )
    client = _ProdShapeClient(
        issues={
            1: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
            2: {
                "state": "OPEN",
                "title": "t",
                "body": _BODY_WITH_OPEN_DEP,
                "labels": [],
            },
            99: {
                "state": "OPEN",
                "title": "t",
                "body": _VALID_BODY,
                "labels": [],
            },
        },
        open_issue_rows=[
            {"number": 1, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
            {
                "number": 2,
                "title": "t",
                "state": "open",
                "body": _BODY_WITH_OPEN_DEP,
                "labels": [],
            },
            {"number": 99, "title": "t", "state": "open", "body": _VALID_BODY, "labels": []},
        ],
    )
    _patch_dispatch_gates(monkeypatch, qmod)
    _patch_single_tick_plan(monkeypatch, qmod)

    queue_plan = plan(store, client, now=_FIXED_NOW)
    by_issue = {entry.issue: entry for entry in queue_plan.entries}
    assert by_issue[2].decision == "wait"
    assert by_issue[2].reason == "precondition"
    assert by_issue[1].decision == "dispatch"
    assert by_issue[1].reason == "ok"
