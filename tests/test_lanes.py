"""Tests for lanes planning, apply, and report state (#4792)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import yaml

from issuesmith.config import IssuesmithConfig, load_config, reset_config_cache
from issuesmith.lanes import (
    IssueView,
    Ledger,
    apply,
    count_merge_done_since,
    load_ledger,
    plan,
    plan_to_dict,
    resolve_report_since,
    save_report_state,
)
from issuesmith.queue import PlanEntry, QueuePlan
from issuesmith.queue_store import QueueRequest, QueueSnapshot, QueueStore

_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
_BODY_OK = "```yaml\ntarget_repo: org/repo\nbase_branch: main\n```\n"


def _lane_client(
    *issue_numbers: int,
    bodies: dict[int, str] | None = None,
    labels: dict[int, list[dict[str, str]]] | None = None,
) -> MagicMock:
    bodies = bodies or {}
    labels = labels or {}

    client = MagicMock()

    def issue_get(number: int, fields=None):
        return {
            "number": number,
            "state": "open",
            "labels": labels.get(number, []),
            "body": bodies.get(number, _BODY_OK),
        }

    client.issue_get.side_effect = issue_get
    return client


def _cfg(tmp_path: Path, **extra: object) -> IssuesmithConfig:
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump({"repo": "org/repo", **extra}), encoding="utf-8")
    reset_config_cache()
    return load_config(path)


def _snapshot(
    *,
    in_flight: list[dict] | None = None,
    active: list[tuple[int, str, str]] | None = None,
) -> QueueSnapshot:
    requests: dict[str, QueueRequest] = {}
    order: list[str] = []
    for idx, (issue, phase, requested_at) in enumerate(active or []):
        rid = f"r{idx}"
        requests[rid] = QueueRequest(
            request_id=rid,
            issue=issue,
            phase=phase,
            source="test",
            actor_kind="automation",
            priority="normal",
            requested_at=requested_at,
            requested_by=("test",),
        )
        order.append(rid)
    return QueueSnapshot(
        schema_version=1,
        revision=0,
        active_order=order,
        completed_request_ids=[],
        last_triaged_revision=0,
        halt=False,
        halt_reason=None,
        requests=requests,
        in_flight=list(in_flight or []),
    )


def test_plan_one_enqueue_from_first_lane(tmp_path: Path):
    cfg = _cfg(tmp_path)
    ledger = Ledger(lanes={"a": [1], "b": [2]})
    issues = {
        1: IssueView(1, ()),
        2: IssueView(2, ()),
    }
    snap = _snapshot()
    role_map = {"design": "claude", "implementation": "cursor"}
    lane_plan = plan(
        ledger,
        snap,
        issues,
        cfg,
        _T0,
        False,
        client=_lane_client(1, 2),
        role_engine_map=role_map,
    )
    assert len(lane_plan.enqueue) == 1
    assert lane_plan.enqueue[0]["issue"] == 1


def test_hold_skipped_lane_blocked(tmp_path: Path):
    cfg = _cfg(tmp_path)
    ledger = Ledger(lanes={"lane": [10, 11]}, hold={10})
    issues = {
        11: IssueView(11, ("issuesmith:andon-decision",)),
    }
    snap = _snapshot()
    lane_plan = plan(
        ledger,
        snap,
        issues,
        cfg,
        _T0,
        False,
        client=_lane_client(11),
        role_engine_map={"design": "claude", "implementation": "cursor"},
    )
    assert lane_plan.candidates == []
    assert any(e["kind"] == "lane_blocked" for e in lane_plan.escalations)


def test_stale_queued_and_api_low(tmp_path: Path):
    cfg = _cfg(tmp_path)
    ledger = Ledger(lanes={"a": [1]})
    old = (_T0 - timedelta(hours=2)).isoformat()
    snap = _snapshot(active=[(5, "develop", old)])
    issues = {1: IssueView(1, ())}
    lane_plan = plan(
        ledger,
        snap,
        issues,
        cfg,
        _T0,
        False,
        client=_lane_client(1, 5),
        role_engine_map={"design": "claude", "implementation": "cursor"},
    )
    assert any(e["kind"] == "stale_queued" for e in lane_plan.escalations)

    api_plan = plan(
        ledger,
        snap,
        issues,
        cfg,
        _T0,
        True,
        client=_lane_client(1, 5),
        role_engine_map={"design": "claude", "implementation": "cursor"},
    )
    assert api_plan.enqueue == []
    assert any(e["kind"] == "api_low" for e in api_plan.escalations)


def test_apply_calls_enqueue(tmp_path: Path):
    store = MagicMock()
    lane_plan = plan(
        Ledger(lanes={}),
        _snapshot(),
        {},
        _cfg(tmp_path),
        _T0,
        False,
        client=_lane_client(),
        role_engine_map={"design": "claude", "implementation": "cursor"},
    )
    lane_plan.enqueue = [{"issue": 1, "phase": "draft"}]
    apply(lane_plan, store)
    store.enqueue.assert_called_once()


def test_resolve_report_since_daily(tmp_path: Path):
    cfg = _cfg(tmp_path)
    now = datetime(2026, 10, 8, 15, 0, tzinfo=timezone.utc)
    resolved = resolve_report_since("daily", now, cfg.timezone)
    assert "00:00:00" in resolved


def test_load_ledger(tmp_path: Path):
    path = tmp_path / "lanes.yaml"
    path.write_text(
        yaml.safe_dump({"lanes": {"main": [1, 2]}, "queued_stale_minutes": 45}),
        encoding="utf-8",
    )
    ledger = load_ledger(path)
    assert ledger.lanes["main"] == [1, 2]
    assert ledger.queued_stale_minutes == 45


def test_save_report_state_atomic_round_trip(tmp_path: Path):
    state_path = tmp_path / "lanes.state.json"
    save_report_state(state_path, {"last_report_at": "2026-10-09T00:00:00+09:00"})
    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        "last_report_at": "2026-10-09T00:00:00+09:00"
    }
    assert [p.name for p in tmp_path.iterdir()] == [state_path.name]


def _lane_plan(tmp_path: Path, **kwargs):
    issues: dict[int, IssueView] = kwargs.get("issues") or {}
    config = kwargs.pop("config", None) or _cfg(tmp_path)
    client = kwargs.pop("client", None)
    if client is None:
        label_map = {
            number: [{"name": label} for label in view.labels]
            for number, view in issues.items()
        }
        client = _lane_client(*issues.keys(), labels=label_map)
    defaults = {
        "ledger": Ledger(lanes={}),
        "snapshot": _snapshot(),
        "issues": {},
        "config": config,
        "now": _T0,
        "api_low": False,
        "client": client,
        "role_engine_map": {"design": "claude", "implementation": "cursor"},
    }
    defaults.update(kwargs)
    return plan(**defaults)


def test_plan_lane_emits_only_head(tmp_path: Path):
    """Refs #8708 AC1."""
    cfg = _cfg(tmp_path, concurrency={"default": 3})
    ledger = Ledger(lanes={"chain": [101, 102, 103]})
    issues = {
        101: IssueView(101, ()),
        102: IssueView(102, ()),
        103: IssueView(103, ()),
    }
    lane_plan = _lane_plan(tmp_path, ledger=ledger, issues=issues, config=cfg)
    # 3 free slots before planning; only the lane head consumes one.
    assert lane_plan.slots["claude"]["free"] == 2
    assert [c["issue"] for c in lane_plan.candidates] == [101]
    assert all(c["depth"] == 0 for c in lane_plan.candidates)
    assert [e["issue"] for e in lane_plan.enqueue] == [101]


def test_plan_two_lanes_emit_one_head_each(tmp_path: Path):
    """Refs #8708 AC2."""
    cfg = _cfg(tmp_path, concurrency={"default": 1, "per_engine": {"claude": 2}})
    ledger = Ledger(lanes={"left": [1], "right": [2]})
    issues = {1: IssueView(1, ()), 2: IssueView(2, ())}
    lane_plan = _lane_plan(tmp_path, ledger=ledger, issues=issues, config=cfg)
    assert {e["issue"] for e in lane_plan.enqueue} == {1, 2}


def test_plan_waits_when_head_preconditions_fail(tmp_path: Path):
    """Refs #8708 AC3."""
    dep_body = (
        _BODY_OK
        + "\n## Dependencies\n\n| # | Issue |\n| --- | --- |\n| 1 | #2999 |\n"
    )
    cfg = _cfg(tmp_path)
    ledger = Ledger(lanes={"chain": [1, 2]})
    issues = {1: IssueView(1, ()), 2: IssueView(2, ())}
    client = _lane_client(
        1,
        2,
        bodies={1: dep_body, 2: _BODY_OK},
        labels={number: [] for number in (1, 2)},
    )

    class _DepClient:
        def issue_get(self, number: int, fields=None):
            if number == 2999:
                return {
                    "number": 2999,
                    "state": "OPEN",
                    "title": "dep",
                    "labels": [],
                    "body": "",
                }
            return client.issue_get(number, fields=fields)

        def api_request(self, *args, **kwargs):
            return []

        def pr_list(self, *args, **kwargs):
            return []

    blocked = _lane_plan(
        tmp_path,
        ledger=ledger,
        issues=issues,
        config=cfg,
        client=_DepClient(),
    )
    assert blocked.enqueue == []
    head_waits = [
        w for w in blocked.waits if w["issue"] == 1 and w["reason"] == "precondition"
    ]
    assert len(head_waits) == 1
    assert head_waits[0]["lane"] == "chain"
    assert head_waits[0]["detail"]
    assert not any(c["issue"] == 2 for c in blocked.candidates)

    class _ClosedDepClient(_DepClient):
        def issue_get(self, number: int, fields=None):
            if number == 2999:
                return {
                    "number": 2999,
                    "state": "closed",
                    "title": "dep",
                    "labels": [],
                    "body": "",
                }
            return client.issue_get(number, fields=fields)

    released = _lane_plan(
        tmp_path,
        ledger=ledger,
        issues=issues,
        config=cfg,
        client=_ClosedDepClient(),
    )
    assert [e["issue"] for e in released.enqueue] == [1]

    after_head_closed = _lane_plan(
        tmp_path,
        ledger=ledger,
        issues={1: IssueView(1, (), state="closed"), 2: IssueView(2, ())},
        config=cfg,
        client=_ClosedDepClient(),
    )
    assert [e["issue"] for e in after_head_closed.enqueue] == [2]


def test_plan_phase_follows_queue_next_phase(tmp_path: Path, monkeypatch):
    """Refs #8708 AC4."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "org/repo",
                "phases": [
                    {
                        "name": "draft",
                        "role": "design",
                        "entry_step": "b1",
                        "handler": "brushup",
                        "writes_files": False,
                        "advance_when": ["deps_terminal"],
                    },
                    {
                        "name": "sub",
                        "role": "implementation",
                        "entry_step": "sub-ready",
                        "handler": "subissue",
                        "writes_files": False,
                        "preconditions": ["draft-done", "scope:milestone"],
                        "advance_when": ["deps_terminal"],
                    },
                    {
                        "name": "develop",
                        "role": "implementation",
                        "entry_step": "cp2",
                        "handler": "impl",
                        "preconditions": ["draft-done"],
                        "excludes": ["scope:milestone"],
                        "advance_when": ["deps_terminal"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    cfg = load_config(cfg_path)
    ledger = Ledger(lanes={"a": [42]})
    issues = {42: IssueView(42, ("issuesmith:draft-done",))}
    lane_plan = _lane_plan(tmp_path, ledger=ledger, issues=issues, config=cfg)
    assert lane_plan.enqueue[0]["phase"] == "develop"


def test_plan_counts_stale_queued_against_slots(tmp_path: Path):
    """Refs #8708 AC5."""
    cfg = _cfg(tmp_path, concurrency={"default": 1, "per_engine": {"cursor": 1}})
    ledger = Ledger(lanes={"a": [1]})
    old = (_T0 - timedelta(hours=2)).isoformat()
    snap = _snapshot(active=[(5, "develop", old)])
    issues = {1: IssueView(1, ("issuesmith:draft-done",))}
    lane_plan = _lane_plan(
        tmp_path,
        ledger=ledger,
        issues=issues,
        snapshot=snap,
        config=cfg,
    )
    assert lane_plan.slots["cursor"]["free"] == 0
    assert lane_plan.enqueue == []
    assert any(e["kind"] == "stale_queued" for e in lane_plan.escalations)


def test_plan_skips_hold_and_uses_next_as_head(tmp_path: Path):
    """Refs #8708 AC6."""
    cfg = _cfg(tmp_path)
    ledger = Ledger(lanes={"lane": [10, 11]}, hold={10})
    issues = {11: IssueView(11, ())}
    lane_plan = _lane_plan(tmp_path, ledger=ledger, issues=issues, config=cfg)
    assert [e["issue"] for e in lane_plan.enqueue] == [11]


def test_high_priority_enqueued_first_and_applied_as_high(tmp_path: Path):
    """Refs #8708: high across lanes wins when only one slot is free."""
    cfg = _cfg(tmp_path, concurrency={"default": 1, "per_engine": {"claude": 2}})
    ledger = Ledger(lanes={"a": [1], "b": [2]}, high={2})
    issues = {1: IssueView(1, ()), 2: IssueView(2, ())}
    snap = _snapshot(in_flight=[{"issue": 99, "engine": "claude", "role": "design"}])
    role_map = {"design": "claude", "implementation": "cursor"}
    lane_plan = plan(
        ledger,
        snap,
        issues,
        cfg,
        _T0,
        False,
        client=_lane_client(
            1,
            2,
            labels={number: [] for number in (1, 2)},
        ),
        role_engine_map=role_map,
    )
    assert len(lane_plan.enqueue) == 1
    assert lane_plan.enqueue[0]["issue"] == 2
    assert lane_plan.enqueue[0]["priority"] == "high"

    store = MagicMock()
    apply(lane_plan, store)
    store.enqueue.assert_called_once()
    assert store.enqueue.call_args.kwargs["priority"] == "high"


def test_plan_carries_queue_wait_reasons(tmp_path: Path):
    """Issue #7326: queue wait reasons surface in lane plan JSON."""
    entries = (
        PlanEntry("r1", 10, "develop", "cursor", "wait", "precondition", "dependencies not satisfied"),
        PlanEntry("r2", 11, "merge", "cursor", "wait", "engine_paused", "cursor paused"),
        PlanEntry("r3", 12, "draft", "claude", "wait", "slot_full", "no slots"),
        PlanEntry("r4", 0, "", None, "wait", "halt", "halted for maintenance"),
    )
    queue_plan = QueuePlan(revision=1, entries=entries, halt=True)
    lane_plan = _lane_plan(tmp_path, queue_plan=queue_plan)
    as_dict = plan_to_dict(lane_plan)
    assert as_dict["halt"] is True
    reasons = {w["issue"]: w["reason"] for w in as_dict["waits"]}
    assert reasons[10] == "precondition"
    assert reasons[11] == "engine_paused"
    assert reasons[12] == "slot_full"
    kinds = {e["kind"] for e in lane_plan.escalations}
    assert "queue_halt" in kinds
    assert "engine_paused" in kinds
    paused = [e for e in lane_plan.escalations if e["kind"] == "engine_paused"]
    assert len(paused) == 1
    assert paused[0]["engine"] == "cursor"


def test_lane_candidate_develop_from_record_without_labels(tmp_path: Path):
    """Refs #9446 AC9 — lane plan picks develop from the phase record alone."""
    from dataclasses import replace

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "org/repo",
                "phases": [
                    {
                        "name": "draft",
                        "role": "design",
                        "entry_step": "b1",
                        "handler": "brushup",
                        "writes_files": False,
                        "advance_when": ["deps_terminal"],
                    },
                    {
                        "name": "sub",
                        "role": "implementation",
                        "entry_step": "sub-ready",
                        "handler": "subissue",
                        "writes_files": False,
                        "preconditions": ["draft-done", "scope:milestone"],
                        "advance_when": ["deps_terminal"],
                    },
                    {
                        "name": "develop",
                        "role": "implementation",
                        "entry_step": "cp2",
                        "handler": "impl",
                        "preconditions": ["draft-done"],
                        "excludes": ["scope:milestone"],
                        "advance_when": ["deps_terminal"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    import os

    os.environ["ISSUESMITH_CONFIG"] = str(cfg_path)
    reset_config_cache()
    cfg = load_config(cfg_path)
    ledger = Ledger(lanes={"a": [7]})
    issues = {7: IssueView(7, ())}
    snap = replace(_snapshot(), issue_phases={7: {"draft": "done"}})
    lane_plan = _lane_plan(tmp_path, ledger=ledger, issues=issues, config=cfg, snapshot=snap)
    assert lane_plan.candidates == [
        {"lane": "a", "issue": 7, "phase": "develop", "depth": 0, "priority": "normal"}
    ]


def test_count_merge_done_since_uses_record_only(tmp_path: Path, monkeypatch):
    """Refs #9446 AC10 — closed Issues count only when the record shows final phase done."""
    cfg = _cfg(
        tmp_path,
        paths={
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "lock"),
        },
    )
    merge_done = cfg.phase_labels("merge")[2]
    since = "2026-01-01T00:00:00+00:00"
    store = QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )
    store.set_issue_phases(1, {"draft": "done", "develop": "done", "merge": "done"})
    store.set_issue_phases(2, {})

    class _Client:
        def api_request(self, path, paginate=False):
            if "state=closed" not in path:
                return []
            return [
                {
                    "number": 1,
                    "state": "closed",
                    "closed_at": "2026-01-02T12:00:00Z",
                    "labels": [{"name": merge_done}],
                },
                {
                    "number": 2,
                    "state": "closed",
                    "closed_at": "2026-01-02T12:00:00Z",
                    "labels": [],
                },
                {
                    "number": 3,
                    "state": "closed",
                    "closed_at": "2025-12-31T12:00:00Z",
                    "labels": [{"name": merge_done}],
                },
                {
                    "number": 4,
                    "state": "closed",
                    "closed_at": "2026-01-02T12:00:00Z",
                    "pull_request": {"url": "http://example/pr"},
                    "labels": [{"name": merge_done}],
                },
            ]

    assert count_merge_done_since(_Client(), since, cfg) == 1


def test_count_merge_done_since_since_param_is_utc_without_plus(tmp_path: Path, monkeypatch):
    """+09:00 in since must not appear in the closed-issues API path (+ becomes space)."""
    cfg = _cfg(
        tmp_path,
        paths={
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "lock"),
        },
    )
    captured: list[str] = []

    class _Client:
        def api_request(self, path, paginate=False):
            captured.append(path)
            return []

    since = "2026-01-01T09:00:00+09:00"
    count_merge_done_since(_Client(), since, cfg)
    assert captured
    assert "+" not in captured[0]
    assert "since=2026-01-01T00:00:00Z" in captured[0]


