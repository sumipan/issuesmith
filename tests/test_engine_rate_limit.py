"""Tests for rate limit pause TTL (#4987)."""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from ghdag.llm import LLMResult
from ghdag.quota import EngineQuotaState, QuotaSnapshot

from issuesmith.engine import (
    DEFAULT_PAUSE_TTL_SEC,
    RetryReason,
    RetrySignal,
    RoleSelection,
    _execute,
    _rate_limit_evidence,
)

_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

# ---- config ----


def test_pause_ttl_defaults_to_3600():
    assert DEFAULT_PAUSE_TTL_SEC == 3600


# ---- _rate_limit_evidence ----


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: 429 Too Many Requests",
        "HTTP status 429",
        "rate_limit_exceeded",
        "rate-limited",
        "ratelimit",
        "RESOURCE_EXHAUSTED",
        "quota exceeded",
    ],
)
def test_rate_limit_evidence_matches(stderr: str):
    evidence = _rate_limit_evidence(stderr)
    assert evidence is not None
    assert evidence == _rate_limit_evidence(stderr)


def test_rate_limit_evidence_first_matching_line_after_noise():
    stderr = "issue #5429\nError: 429 Too Many Requests\nrate limit again"
    assert _rate_limit_evidence(stderr) == "Error: 429 Too Many Requests"


def test_rate_limit_evidence_truncates_to_200_chars():
    long_tail = "x" * 250
    stderr = f"rate limit exceeded {long_tail}"
    evidence = _rate_limit_evidence(stderr)
    assert evidence is not None
    assert len(evidence) == 200


def test_rate_limit_evidence_normalizes_whitespace():
    stderr = "rate   limit\texceeded"
    assert _rate_limit_evidence(stderr) == "rate limit exceeded"


# ---- engine ----


def _state(status, resume_at=None):
    return EngineQuotaState(
        status=status,
        observed_at=_T0,
        resume_at=resume_at,
        reason=None,
    )


def _snap(engines):
    return QuotaSnapshot(
        engines=engines,
        draining_engines={},
        running_tasks={},
        limits={},
    )


def _result(engine="claude", *, rc=0, body="ok"):
    return LLMResult(stdout="", stderr="",
        body=body,
        usage=None,
        returncode=rc,
        failure_class=None,
        engine_used=engine,
        model_used="m",
        attempts=1,
        quota_reported=False,
        additional_tags={},
    )


@pytest.fixture
def exe_mocks(monkeypatch):
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="claude", model="m"),
    )
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)
    cm = MagicMock(return_value=_result())
    monkeypatch.setattr("issuesmith.engine.call", cm)
    qg = MagicMock()
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: qg)
    return {"call": cm, "quota_gate": qg}


def _call_with_stderr(stderr: str, result: LLMResult):
    def _inner(*_args, **_kwargs):
        return dataclasses.replace(result, stderr=stderr)

    return _inner


def _no_fallback(exe_mocks, *, stderr: str = "Error: 429 Too Many Requests"):
    available = _snap({"claude": _state("available"), "codex": _state("available")})
    paused = _snap({"claude": _state("paused"), "codex": _state("paused")})
    exe_mocks["quota_gate"].snapshot.side_effect = [available, paused]
    exe_mocks["call"].side_effect = _call_with_stderr(
        stderr,
        _result("claude", rc=1, body="issue #5429 only in body"),
    )


def _report_kwargs(exe_mocks):
    exe_mocks["quota_gate"].report.assert_called_once()
    return exe_mocks["quota_gate"].report.call_args.kwargs


def test_retry_signal_after_equals_resume_at(exe_mocks):
    _no_fallback(exe_mocks)
    with pytest.raises(RetrySignal) as exc_info:
        _execute("design", "prompt")
    assert exc_info.value.reason == RetryReason.RATE_LIMITED
    assert exc_info.value.after == _report_kwargs(exe_mocks)["resume_at"]


def test_false_positive_stderr_does_not_pause(exe_mocks):
    available = _snap({"claude": _state("available"), "codex": _state("available")})
    exe_mocks["quota_gate"].snapshot.return_value = available
    exe_mocks["call"].side_effect = _call_with_stderr(
        "issue #5429",
        _result("claude", rc=1, body="failed"),
    )
    _execute("design", "prompt")
    exe_mocks["quota_gate"].report.assert_not_called()


def test_rate_limit_on_node_is_reported_not_written_to_state(monkeypatch, tmp_path):
    """#9893 AC2: node quota view records rate-limit pause without controller state."""
    from ghdag.quota import QuotaGate

    view_path = tmp_path / "task.quota-view.json"
    controller_state = tmp_path / "jobs" / "quota-gate.json"
    view_gate = QuotaGate(view_path)
    view_gate.report(engine="claude", status="available", observed_at=_T0)

    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(view_path))
    monkeypatch.setattr("issuesmith.engine.QUOTA_STATE_PATH", controller_state)
    claude_model = "claude-sonnet-4-6"
    monkeypatch.setattr(
        "issuesmith.engine.HEAVY_ROUTES",
        {"design": (("claude", claude_model),)},
    )
    monkeypatch.setattr("issuesmith.engine.ROLE_ENGINES", {"design": ("claude",)})
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="claude", model=claude_model),
    )
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)
    monkeypatch.setattr("issuesmith.engine.time.sleep", lambda *a, **k: None)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_claude = bin_dir / "claude"
    fake_claude.write_text(
        '#!/bin/sh\nprintf "%s\\n" "Error: 429 Too Many Requests" >&2\nexit 1\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    with pytest.raises(RetrySignal) as exc_info:
        _execute("design", "prompt")

    assert exc_info.value.reason == RetryReason.RATE_LIMITED
    assert not controller_state.exists()

    reports_path = view_path.with_name(
        view_path.name.replace(".quota-view.json", ".quota-reports.jsonl")
    )
    report_lines = [
        json.loads(line)
        for line in reports_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    reports = [entry for entry in report_lines if entry.get("op") == "report"]
    assert len(reports) == 1
    assert reports[0]["engine"] == "claude"
    assert reports[0]["status"] == "paused"
