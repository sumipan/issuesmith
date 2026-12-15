"""Tests for _execute() quota wait polling when all engines are paused."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from ghdag.dag import parse_reply_block
from ghdag.llm import LLMResult
from ghdag.metrics import FailureClass
from ghdag.quota import AdmissionDecision, EngineQuotaState, QuotaSnapshot

from issuesmith.engine import (
    _RETRY_INTERVAL_SEC_DEFAULT,
    _RETRY_WAIT_MAX_SECONDS,
    _WAIT_MAX_SEC_DEFAULT,
    RetrySignal,
    RoleSelection,
    _execute,
    _wait_poll_sec,
)
from issuesmith.ops import dispatch as dispatch_mod

_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _paused(resume_at: datetime | None, *, reason: str = "quota") -> EngineQuotaState:
    return EngineQuotaState(
        status="paused",
        observed_at=_T0,
        resume_at=resume_at,
        reason=reason,
    )


def _available() -> EngineQuotaState:
    return EngineQuotaState(
        status="available",
        observed_at=_T0,
        resume_at=None,
        reason=None,
    )


def _snapshot(engines: dict[str, EngineQuotaState]) -> QuotaSnapshot:
    return QuotaSnapshot(
        engines=engines,
        draining_engines={},
        running_tasks={},
        limits={},
    )


def _success_result(engine: str = "claude") -> LLMResult:
    return LLMResult(stdout="", stderr="",
        body="ok",
        usage=None,
        returncode=0,
        failure_class=None,
        engine_used=engine,
        model_used="m",
        attempts=1,
        quota_reported=False,
        additional_tags={},
    )


class _FakeClock:
    """Controllable monotonic clock for wait-loop tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingQuotaGate:
    def __init__(self) -> None:
        self.snapshot_result = None
        self.snapshot_side_effect = None
        self.snapshot_calls = 0
        self.reports: list[dict] = []

    def snapshot(self):
        self.snapshot_calls += 1
        if self.snapshot_side_effect is not None:
            return self.snapshot_side_effect()
        return self.snapshot_result

    def report(self, **kwargs):
        self.reports.append(dict(kwargs))

    def begin_run(self, **kwargs):
        return AdmissionDecision(
            allowed=True, status="RUNNING", reason=None, resume_at=None
        )

    def finish_run(self, **kwargs):
        return True


class RecordingCallManaged:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.return_value = None
        self.side_effect = None

    def __call__(self, *args, **kwargs):
        record = dict(kwargs)
        if args:
            record["content"] = args[0]
        self.calls.append(record)
        if self.side_effect is not None:
            if isinstance(self.side_effect, list):
                item = self.side_effect.pop(0)
                return item
            return self.side_effect
        return self.return_value


@pytest.fixture
def execute_mocks(monkeypatch):
    """Common mocks for _execute() tests."""
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="claude", model="m"),
    )
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)

    call = RecordingCallManaged()
    call.return_value = _success_result()
    monkeypatch.setattr("issuesmith.engine.call", call)
    sleep = MagicMock()
    monkeypatch.setattr("issuesmith.engine.time.sleep", sleep)

    quota_gate = RecordingQuotaGate()
    monkeypatch.setattr(
        "issuesmith.engine.task_quota",
        lambda state_path: quota_gate,
    )

    return {
        "call": call,
        "sleep": sleep,
        "quota_gate": quota_gate,
    }


def _install_fake_clock(monkeypatch, sleep_mock: MagicMock) -> _FakeClock:
    clock = _FakeClock()

    def fake_sleep(seconds: float) -> None:
        clock.advance(float(seconds))

    sleep_mock.side_effect = fake_sleep
    monkeypatch.setattr("issuesmith.engine.time.monotonic", clock.monotonic)
    return clock


def test_retry_wait_max_seconds_constant():
    assert _RETRY_WAIT_MAX_SECONDS == 1800
    assert _WAIT_MAX_SEC_DEFAULT == 21600
    assert _RETRY_INTERVAL_SEC_DEFAULT == 3600


@pytest.mark.parametrize(
    ("poll", "interval", "expected"),
    [
        ("30", None, 30),
        ("45", "10", 45),  # POLL takes precedence
        (None, "45", 45),  # when unset, INTERVAL is compatible
        (None, None, 60),
        ("0", None, 60),
        ("-1", None, 60),
        ("61", None, 60),
        ("abc", None, 60),
        (None, "0", 60),
        (None, "3600", 60),  # legacy default 3600 also normalized to 60
        ("1", None, 1),
        ("60", None, 60),
    ],
)
def test_wait_poll_sec_normalization(monkeypatch, poll, interval, expected):
    monkeypatch.delenv("ISSUESMITH_ENGINE_WAIT_POLL_SEC", raising=False)
    monkeypatch.delenv("ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC", raising=False)
    if poll is not None:
        monkeypatch.setenv("ISSUESMITH_ENGINE_WAIT_POLL_SEC", poll)
    if interval is not None:
        monkeypatch.setenv("ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC", interval)
    assert _wait_poll_sec() == expected


def test_quota_exhausted_waits_only_on_failed_engine(
    execute_mocks, monkeypatch, capsys
):
    """Refs #10037 AC3 — quota exhausted pauses only the engine that failed."""
    codex_resume = _T0 + timedelta(hours=2)
    claude_resume = _T0 + timedelta(hours=3)
    monkeypatch.setattr(
        "issuesmith.engine.HEAVY_ROUTES",
        {"design": (("claude", "m"), ("codex", "m"))},
    )
    monkeypatch.setattr(
        "issuesmith.engine.ROLE_ENGINES",
        {"design": ("claude", "codex")},
    )
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="codex", model="m"),
    )
    execute_mocks["call"].return_value = LLMResult(
        stdout="",
        stderr="",
        body="",
        usage=None,
        returncode=1,
        failure_class=FailureClass.QUOTA_EXHAUSTED,
        engine_used="codex",
        model_used="m",
        attempts=1,
        quota_reported=True,
        additional_tags={},
    )
    snapshot_calls = {"n": 0}

    def _next_snapshot():
        snapshot_calls["n"] += 1
        if snapshot_calls["n"] == 1:
            return _snapshot(
                {"claude": _paused(claude_resume), "codex": _available()}
            )
        return _snapshot(
            {"claude": _paused(claude_resume), "codex": _paused(codex_resume)}
        )

    execute_mocks["quota_gate"].snapshot_side_effect = _next_snapshot
    monkeypatch.setenv("GHDAG_TASK_UUID", "uuid-exhausted")

    with pytest.raises(RetrySignal) as exc_info:
        _execute("design", "prompt")

    sig = exc_info.value
    assert sig.cause == "quota_exhausted"
    assert sig.engines == ("codex",)
    assert sig.after == codex_resume

    dispatch_mod._handle_retry_signal(sig, "design", None, task_uuid="uuid-exhausted")
    captured = capsys.readouterr()
    block = parse_reply_block(captured.out)
    assert block is not None
    assert block.status == "wait_quota"
    assert block.engines == ("codex",)
    assert block.reason == "quota_exhausted"
    assert block.after == codex_resume.isoformat()


def test_run_verified_emit_propagates_quota_retry(execute_mocks, monkeypatch, tmp_path):
    from issuesmith.engine import run_verified

    execute_mocks["call"].return_value = LLMResult(stdout="", stderr="",
        body="",
        usage=None,
        returncode=1,
        failure_class=FailureClass.QUOTA_EXHAUSTED,
        engine_used="codex",
        model_used="m",
        attempts=1,
        quota_reported=True,
        additional_tags={},
    )
    snap = _snapshot({"claude": _available(), "codex": _available()})
    execute_mocks["quota_gate"].snapshot_result = snap

    template = tmp_path / "order.md"
    template.write_text("prompt", encoding="utf-8")

    with pytest.raises(RetrySignal):
        run_verified(
            "design",
            str(template),
            [],
            ["PASS"],
            "FAIL",
            "true",
            str(template),
            cwd=str(tmp_path),
            emit_status="PASS",
        )
