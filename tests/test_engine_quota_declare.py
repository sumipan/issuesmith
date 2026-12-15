"""Tests for _execute() declaring LLM runs to the ghdag QuotaGate (#4789)."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from ghdag.dag import parse_reply_block
from ghdag.llm import LLMResult
from ghdag.quota import AdmissionDecision, EngineQuotaState, QuotaSnapshot

from issuesmith.engine import (
    RetryReason,
    RetrySignal,
    RoleSelection,
    _execute,
)
from issuesmith.ops import dispatch as dispatch_mod

ENGINES = ["claude", "cursor", "codex"]
ROUTE_ENGINES = ("claude", "cursor", "codex")
ROLE = "implementation"
TASK_UUID = "uuid-1"

_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _available() -> EngineQuotaState:
    return EngineQuotaState(
        status="available",
        observed_at=_T0,
        resume_at=None,
        reason=None,
    )


def _snapshot() -> QuotaSnapshot:
    return QuotaSnapshot(
        engines={engine: _available() for engine in ENGINES},
        draining_engines={},
        running_tasks={},
        limits={},
    )


def _result(
    engine: str = "claude", *, returncode: int = 0, body: str = "ok"
) -> LLMResult:
    return LLMResult(stdout="", stderr="",
        body=body,
        usage=None,
        returncode=returncode,
        failure_class=None,
        engine_used=engine,
        model_used="m",
        attempts=1,
        quota_reported=False,
        additional_tags={},
    )


def _allowed() -> AdmissionDecision:
    return AdmissionDecision(
        allowed=True, status="RUNNING", reason=None, resume_at=None
    )


class RecordingQuotaGate:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events
        self.begin_runs: list[dict] = []
        self.finish_runs: list[dict] = []
        self.snapshot_result = _snapshot()
        self.begin_run_result = _allowed()
        self.begin_run_side_effect = None
        self.finish_run_side_effect = None

    def snapshot(self) -> QuotaSnapshot:
        return self.snapshot_result

    def begin_run(self, **kwargs):
        if self.events is not None:
            self.events.append("begin_run")
        self.begin_runs.append(dict(kwargs))
        if self.begin_run_side_effect is not None:
            if isinstance(self.begin_run_side_effect, list):
                return self.begin_run_side_effect.pop(0)
            raise self.begin_run_side_effect
        return self.begin_run_result

    def finish_run(self, **kwargs):
        if self.events is not None:
            self.events.append("finish_run")
        self.finish_runs.append(dict(kwargs))
        if self.finish_run_side_effect is not None:
            raise self.finish_run_side_effect
        return True

    def report(self, **kwargs):
        return None


class RecordingCallManaged:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events
        self.calls: list[dict] = []
        self.return_value = _result()
        self.side_effect = None

    def __call__(self, *args, **kwargs):
        if self.events is not None:
            self.events.append("call")
        record = dict(kwargs)
        if args:
            record["content"] = args[0]
        self.calls.append(record)
        if self.side_effect is not None:
            if isinstance(self.side_effect, list):
                item = self.side_effect.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
            if isinstance(self.side_effect, BaseException):
                raise self.side_effect
            return self.side_effect
        return self.return_value


@pytest.fixture
def mocks(monkeypatch, tmp_path):
    monkeypatch.setattr("issuesmith.engine.QUOTA_STATE_PATH", tmp_path / "quota.json")
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)
    monkeypatch.setattr("issuesmith.engine.time.sleep", lambda *a, **k: None)

    events: list[str] = []
    gate = RecordingQuotaGate(events=events)
    call = RecordingCallManaged(events=events)
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: gate)
    monkeypatch.setattr("issuesmith.engine.call", call)

    monkeypatch.setenv("GHDAG_TASK_UUID", TASK_UUID)
    return {"gate": gate, "call": call, "events": events}


def _use_engine(monkeypatch, engine: str) -> None:
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine=engine, model="m"),
    )


@pytest.mark.parametrize("cause", ["paused", "draining", "engine_limit"])
def test_begin_run_denial_replies_wait_slot_for_route_engines(
    mocks, monkeypatch, capsys, cause
):
    """Refs #10037 AC1 — begin_run denial with admission cause defers via wait_slot."""
    monkeypatch.setattr(
        "issuesmith.engine.HEAVY_ROUTES",
        {ROLE: tuple((engine, "m") for engine in ENGINES)},
    )
    monkeypatch.setattr(
        "issuesmith.engine.ROLE_ENGINES",
        {ROLE: ROUTE_ENGINES},
    )
    _use_engine(monkeypatch, "claude")
    resume_at = _T0 + timedelta(minutes=30)
    mocks["gate"].begin_run_result = AdmissionDecision(
        allowed=False,
        status="DEFERRED",
        reason="quota",
        resume_at=resume_at,
        cause=cause,
    )

    with pytest.raises(RetrySignal) as exc_info:
        _execute(ROLE, "prompt")

    sig = exc_info.value
    assert sig.cause == cause
    assert sig.engines == ROUTE_ENGINES

    dispatch_mod._handle_retry_signal(sig, "implement", None, task_uuid=TASK_UUID)
    captured = capsys.readouterr()
    block = parse_reply_block(captured.out)
    assert block is not None
    assert block.status == "wait_slot"
    assert set(block.engines) == set(ROUTE_ENGINES)
    assert block.reason == cause
    assert block.after is None


@pytest.mark.parametrize("engine", ENGINES)
def test_begin_run_denied_raises_quota_paused(mocks, monkeypatch, engine):
    _use_engine(monkeypatch, engine)
    resume_at = _T0 + timedelta(minutes=30)
    mocks["gate"].begin_run_result = AdmissionDecision(
        allowed=False, status="DEFERRED", reason="drain", resume_at=resume_at
    )

    with pytest.raises(RetrySignal) as exc_info:
        _execute(ROLE, "prompt")

    assert exc_info.value.reason == RetryReason.QUOTA_PAUSED
    assert exc_info.value.after == resume_at
    assert exc_info.value.role == ROLE
    assert mocks["call"].calls == []
    assert mocks["gate"].finish_runs == []


def test_finish_run_called_when_call_managed_raises(mocks, monkeypatch):
    _use_engine(monkeypatch, "claude")
    mocks["call"].side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _execute(ROLE, "prompt")

    assert mocks["gate"].finish_runs == [{"task_uuid": TASK_UUID}]


def test_finish_run_called_on_timeout(mocks, monkeypatch):
    _use_engine(monkeypatch, "claude")
    mocks["call"].side_effect = subprocess.TimeoutExpired(cmd="llm", timeout=600)

    result = _execute(ROLE, "prompt")

    assert result.returncode == 124
    assert mocks["gate"].finish_runs == [{"task_uuid": TASK_UUID}]


def test_begin_run_oserror_is_logged_and_ignored(mocks, monkeypatch, capsys):
    _use_engine(monkeypatch, "claude")
    mocks["gate"].begin_run_side_effect = OSError("disk full")

    result = _execute(ROLE, "prompt")

    assert result.returncode == 0
    assert len(mocks["call"].calls) == 1
    assert "quota declare failed" in capsys.readouterr().err


def test_finish_run_valueerror_is_logged_and_ignored(mocks, monkeypatch, capsys):
    _use_engine(monkeypatch, "claude")
    mocks["gate"].finish_run_side_effect = ValueError("bad state")

    result = _execute(ROLE, "prompt")

    assert result.returncode == 0
    assert "quota declare failed" in capsys.readouterr().err


def test_execute_declares_run_in_configured_quota_state(monkeypatch, tmp_path):
    """#9893 AC1: controller context declares runs on paths.quota_state."""
    from ghdag.quota import QuotaGate

    state_path = tmp_path / "jobs" / "quota-gate.json"
    monkeypatch.setattr("issuesmith.engine.QUOTA_STATE_PATH", state_path)
    monkeypatch.delenv("GHDAG_QUOTA_VIEW", raising=False)
    monkeypatch.setenv("GHDAG_TASK_UUID", TASK_UUID)
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)
    monkeypatch.setattr("issuesmith.engine.time.sleep", lambda *a, **k: None)
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="claude", model="m"),
    )

    running_snapshots: list[dict] = []

    def fake_call(*_args, **_kwargs):
        snap = QuotaGate(state_path).snapshot()
        running_snapshots.append(dict(snap.running_tasks))
        return _result()

    monkeypatch.setattr("issuesmith.engine.call", fake_call)

    _execute(ROLE, "prompt")

    assert len(running_snapshots) == 1
    assert TASK_UUID in running_snapshots[0]
    assert running_snapshots[0][TASK_UUID].engine == "claude"
    assert QuotaGate(state_path).snapshot().running_tasks == {}
