"""Behaviour tests for planning in ``issuesmith.lanes``.

Covers ``classify``, ``plan``, ``check``, ``select_workflow`` and
``plan_to_dict``. Phase, role and label names come from the loaded config.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith.config import IssuesmithConfig, get_config, reset_config_cache
from issuesmith.contract import ANDON_PREFIX, QUEUED, WAITING
from issuesmith.lanes import (
    IssueView,
    Ledger,
    check,
    check_to_dict,
    classify,
    plan,
    plan_to_dict,
    select_workflow,
)
from issuesmith.projection import issue_progress
from issuesmith.queue import PlanEntry, QueuePlan
from issuesmith.queue_store import QueueRequest, QueueSnapshot

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
LIMIT_DESIGN = 2  # design-role engine limit written into the config copy
LIMIT_IMPL = 1  # implementation-role engine limit


@pytest.fixture
def cfg(tmp_config: Path) -> IssuesmithConfig:
    """The global config, with explicit per-engine limits for the two roles."""
    roles = list(dict.fromkeys(p.role for p in get_config().phases))
    first, second = (f"eng-{r}" for r in roles[:2])
    tmp_config.write_text(
        tmp_config.read_text()
        + f"\nconcurrency:\n  default: 1\n  per_engine:\n    {first}: {LIMIT_DESIGN}\n    {second}: {LIMIT_IMPL}\n"
    )
    reset_config_cache()
    return get_config()


@pytest.fixture
def role_map(cfg: IssuesmithConfig) -> dict[str, str]:
    return {p.role: f"eng-{p.role}" for p in cfg.phases}


@pytest.fixture
def forge(tmp_path: Path) -> LocalForge:
    f = LocalForge(tmp_path / "forge")
    for i in range(30):
        f.issue_create(f"issue {i + 1}", "")
    return f


def _first(cfg) -> str:
    return cfg.phases[0].name


def _eng(cfg, role_map, phase: str) -> str:
    return role_map[cfg.phase(phase).role]


def _label(cfg, suffix: str) -> str:
    return f"{cfg.label_namespace}:{suffix}"


def _all_done(cfg) -> dict[str, str]:
    return {p.name: "done" for p in cfg.phases}


def _snap(
    *,
    in_flight=(),
    queued: dict[int, tuple[str, datetime]] | None = None,
    phases: dict[int, dict[str, str]] | None = None,
) -> QueueSnapshot:
    requests = {
        f"r{n}": QueueRequest(
            request_id=f"r{n}",
            issue=n,
            phase=ph,
            source="test",
            actor_kind="automation",
            priority="normal",
            requested_at=at.isoformat(),
            requested_by=("test",),
        )
        for n, (ph, at) in (queued or {}).items()
    }
    return QueueSnapshot(
        schema_version=1,
        revision=1,
        active_order=list(requests),
        completed_request_ids=[],
        last_triaged_revision=0,
        halt=False,
        halt_reason=None,
        requests=requests,
        in_flight=list(in_flight),
        issue_phases=phases or {},
    )


def _views(*numbers: int, labels: dict[int, tuple[str, ...]] | None = None, closed=()):
    labels = labels or {}
    return {
        n: IssueView(n, labels.get(n, ()), "closed" if n in closed else "open")
        for n in numbers
    }


def _run(cfg, forge, role_map, ledger, snapshot, issues, api_low=False):
    return plan(
        ledger, snapshot, issues, cfg, NOW, api_low, client=forge, role_engine_map=role_map
    )


def _issues_of(p) -> list[int]:
    return [e["issue"] for e in p.enqueue]


# ---- classify -------------------------------------------------------------


def _progress(cfg, labels=(), recorded=None):
    return issue_progress(labels, recorded, cfg)


def test_classify_done_for_closed_terminal_and_all_phases_done(cfg):
    assert classify(_progress(cfg), closed=True) == "done"
    assert classify(_progress(cfg, [cfg.terminal_labels[0]])) == "done"
    assert classify(_progress(cfg, recorded=_all_done(cfg))) == "done"


@pytest.mark.parametrize(
    ("suffix", "want"),
    [(f"{ANDON_PREFIX}broken", "blocked"), (WAITING, "blocked"), (QUEUED, "busy")],
)
def test_classify_marker_labels(cfg, suffix, want):
    assert classify(_progress(cfg, [_label(cfg, suffix)])) == want


def test_classify_running_phase_is_busy_and_partial_progress_is_candidate(cfg):
    first = _first(cfg)
    assert classify(_progress(cfg, recorded={first: "running"})) == "busy"
    assert classify(_progress(cfg, recorded={first: "done"})) == "candidate"
    assert classify(_progress(cfg)) == "candidate"


# ---- plan: which issue is considered -------------------------------------


def test_only_first_unfinished_issue_of_lane_is_enqueued(cfg, forge, role_map):
    ledger = Ledger(lanes={"a": [1, 2, 3], "b": [4, 5]})
    snap = _snap(phases={1: _all_done(cfg)})
    issues = _views(1, 2, 3, 4, 5, labels={4: (_label(cfg, QUEUED),)})
    p = _run(cfg, forge, role_map, ledger, snap, issues)
    assert _issues_of(p) == [2]
    assert [c["issue"] for c in p.candidates] == [2]


def test_closed_issue_is_passed_over_in_lane(cfg, forge, role_map):
    ledger = Ledger(lanes={"a": [1, 2]})
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1, 2, closed=(1,)))
    assert _issues_of(p) == [2]


def test_hold_issue_is_skipped(cfg, forge, role_map):
    ledger = Ledger(lanes={"a": [1, 2]}, hold={1})
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1, 2))
    assert _issues_of(p) == [2]


def test_blocked_lane_head_raises_escalation_and_blocks_lane(cfg, forge, role_map):
    ledger = Ledger(lanes={"a": [1, 2]})
    issues = _views(1, 2, labels={1: (_label(cfg, WAITING),)})
    p = _run(cfg, forge, role_map, ledger, _snap(), issues)
    assert p.enqueue == []
    assert [(e["kind"], e["issue"]) for e in p.escalations] == [("lane_blocked", 1)]


# ---- plan: capacity -------------------------------------------------------


def test_enqueue_respects_free_slots_per_engine(cfg, forge, role_map):
    first = _first(cfg)
    impl = cfg.phases[-1].name
    lanes = {f"l{n}": [n] for n in range(1, 6)}
    phases = {n: {first: "done"} for n in (4, 5)}
    p = _run(cfg, forge, role_map, Ledger(lanes=lanes), _snap(phases=phases), _views(*range(1, 6)))
    by_engine: dict[str, int] = {}
    for e in p.enqueue:
        by_engine[e["engine"]] = by_engine.get(e["engine"], 0) + 1
    assert by_engine == {_eng(cfg, role_map, first): LIMIT_DESIGN, _eng(cfg, role_map, impl): LIMIT_IMPL}
    assert len(p.enqueue) == LIMIT_DESIGN + LIMIT_IMPL


def test_in_flight_and_fresh_queued_reduce_free_slots(cfg, forge, role_map):
    first = _first(cfg)
    eng = _eng(cfg, role_map, first)
    role = cfg.phase(first).role
    snap = _snap(
        in_flight=[{"issue": 20, "role": role, "engine": eng}],
        queued={21: (first, NOW - timedelta(minutes=1))},
    )
    lanes = {f"l{n}": [n] for n in (1, 2, 3)}
    p = _run(cfg, forge, role_map, Ledger(lanes=lanes), snap, _views(1, 2, 3))
    assert p.slots[eng] == {"limit": LIMIT_DESIGN, "in_flight": 1, "queued_fresh": 1, "free": 0}
    assert p.enqueue == []


def test_high_priority_issues_come_first(cfg, forge, role_map):
    label = "prio:high"
    ledger = Ledger(
        lanes={f"l{n}": [n] for n in (1, 2, 3, 4)}, high={3}, high_labels=(label,)
    )
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1, 2, 3, 4, labels={4: (label,)}))
    assert _issues_of(p) == [3, 4]
    assert {e["priority"] for e in p.enqueue} == {"high"}


def test_backlog_issue_is_enqueued_unless_held(cfg, forge, role_map):
    ledger = Ledger(lanes={}, backlog=[1, 2, 3], hold={2})
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1, 2, 3))
    assert [(e["issue"], e["lane"]) for e in p.enqueue] == [(1, "backlog"), (3, "backlog")]


def test_issue_failing_preconditions_or_fetch_waits_instead_of_enqueue(cfg, forge, role_map):
    forge.issue_close(1)
    ledger = Ledger(lanes={"a": [1], "b": [99]})
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1, 99))
    assert p.enqueue == []
    assert {(w["issue"], w["reason"]) for w in p.waits} == {(1, "precondition"), (99, "precondition")}


# ---- plan: stale queue and API budget ------------------------------------


def test_stale_queued_request_escalates_and_fresh_one_does_not(cfg, forge, role_map):
    first = _first(cfg)
    ledger = Ledger(lanes={}, queued_stale_minutes=30)
    snap = _snap(
        queued={
            21: (first, NOW - timedelta(minutes=31)),
            22: (first, NOW - timedelta(minutes=29)),
        }
    )
    p = _run(cfg, forge, role_map, ledger, snap, {})
    stale = [e for e in p.escalations if e["kind"] == "stale_queued"]
    assert [e["issue"] for e in stale] == [21]


def test_api_low_suppresses_enqueue_and_escalates(cfg, forge, role_map):
    ledger = Ledger(lanes={"a": [1]})
    p = _run(cfg, forge, role_map, ledger, _snap(), _views(1), api_low=True)
    assert p.enqueue == []
    assert any(e["kind"] == "api_low" for e in p.escalations)


# ---- check ----------------------------------------------------------------


def test_check_reports_each_lane_state(cfg, forge, role_map):
    first = _first(cfg)
    ledger = Ledger(
        lanes={
            "hold": [1],
            "busy": [2],
            "running": [9],
            "blocked": [3],
            "ready": [4],
            "unknown": [5],
            "empty": [6],
            "skip": [7, 8],
        },
        hold={1},
    )
    snap = _snap(
        in_flight=[{"issue": 2, "role": cfg.phase(first).role}],
        phases={9: {first: "running"}},
    )
    issues = _views(
        1, 2, 3, 4, 6, 7, 8, 9,
        labels={3: (_label(cfg, f"{ANDON_PREFIX}broken"),)},
        closed=(6, 7),
    )
    result = check(ledger, snap, issues, cfg, NOW, client=forge, role_engine_map=role_map)
    assert result.lane_status == {
        "hold": "hold #1",
        "busy": "busy #2",
        "running": "busy #9",
        "blocked": "blocked #3",
        "ready": f"ready #4 ({first})",
        "unknown": "unknown #5",
        "empty": "empty",
        "skip": f"ready #8 ({first})",
    }
    assert result.in_flight == [2]


def test_check_carries_queue_plan_waits_halt_and_reasons(cfg, forge, role_map):
    first = _first(cfg)
    eng = _eng(cfg, role_map, first)
    snap = _snap(queued={21: (first, NOW - timedelta(minutes=90))})
    entry = lambda reason, detail: PlanEntry("r21", 21, first, eng, "wait", reason, detail)  # noqa: E731
    qp = QueuePlan(1, (entry("engine_paused", "paused"), entry("halt", "stopped")), True)
    result = check(
        Ledger(lanes={}), snap, {}, cfg, NOW,
        client=forge, role_engine_map=role_map, queue_plan=qp, api_remaining=5,
    )
    assert result.plan.halt and result.queued == [21]
    assert result.queued_reasons == {21: "stopped"}
    kinds = {e["kind"] for e in result.plan.escalations}
    assert {"queue_halt", "engine_paused", "stale_queued"} <= kinds
    assert [w["issue"] for w in result.plan.waits] == [21, 21]
    stale = next(e for e in result.plan.escalations if e["kind"] == "stale_queued")
    assert stale["reason"] == "halt"
    data = check_to_dict(result)
    assert json.loads(json.dumps(data)) == data
    assert data["has_work"] and data["api_remaining"] == 5


# ---- plan_to_dict ---------------------------------------------------------


def test_plan_to_dict_is_plain_data(cfg, forge, role_map):
    first = _first(cfg)
    snap = _snap(queued={21: (first, NOW - timedelta(minutes=99))})
    p = _run(cfg, forge, role_map, Ledger(lanes={"a": [1]}), snap, _views(1))
    data = plan_to_dict(p)
    assert json.loads(json.dumps(data)) == data
    assert data["enqueue"] == p.enqueue
    assert data["slots"] == p.slots
    assert data["halt"] is False
    assert data["escalations"] and data["candidates"] == p.candidates


# ---- select_workflow ------------------------------------------------------


def test_select_workflow_filters_by_namespace(cfg):
    default = cfg.label_namespace
    ledger = Ledger(
        lanes={"a": [1, 2, 3, 4]},
        hold={2, 4},
        backlog=[2, 5, 6],
        high={3, 4},
        workflows={"wf-x": [2, 3], "wf-y": [4]},
        default_workflow=default,
    )
    x = select_workflow(ledger, "wf-x")
    assert (x.lanes, x.hold, x.backlog, x.high) == ({"a": [2, 3]}, {2}, [2], {3})
    d = select_workflow(ledger, default)
    assert (d.lanes, d.hold, d.backlog, d.high) == ({"a": [1]}, set(), [5, 6], set())
    assert select_workflow(ledger, "wf-unlisted").lanes == {"a": []}
