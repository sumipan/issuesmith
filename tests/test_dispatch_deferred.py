"""dispatch: RetrySignal -> PIPELINE_STATUS: WAIT_QUOTA (sumipan/nexus#3515, #5757)."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

from ghdag.dag import WaitQuotaSignal, parse_reply_block, parse_wait_quota_signal
from ghdag.llm import list_engines

from issuesmith.engine import ROLE_ENGINES, RetryReason, RetrySignal
from issuesmith.ops import dispatch as dispatch_mod

_KNOWN = frozenset(list_engines())


def _parse(out: str) -> WaitQuotaSignal:
    parsed = parse_wait_quota_signal(out, known_engines=_KNOWN)
    assert isinstance(parsed, WaitQuotaSignal), parsed
    return parsed


def test_naive_after_is_taken_as_utc(capsys):
    naive = datetime(2026, 10, 28, 3, 0, 0)
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=naive, role="design")

    dispatch_mod._handle_retry_signal(sig, "p1", None, task_uuid="t")

    assert _parse(capsys.readouterr().out).after == naive.replace(tzinfo=timezone.utc)


def test_unknown_role_pauses_every_configured_engine(capsys):
    sig = RetrySignal(reason=RetryReason.BRAKE_PAUSED, after=None, role="")

    dispatch_mod._handle_retry_signal(sig, "cp2", None, task_uuid="t")

    expected = {engine for engines in ROLE_ENGINES.values() for engine in engines}
    assert set(_parse(capsys.readouterr().out).engines) == expected


def test_retry_signal_keeps_role():
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None, role="design")
    assert sig.role == "design"


def test_signal_engines_are_written_to_wait_reply(capsys, monkeypatch):
    """Issue #9694 — dispatch wait reply uses RetrySignal.engines when set."""
    monkeypatch.setattr(
        "issuesmith.engine.ROLE_ENGINES",
        {"design": ("codex", "claude", "cursor")},
    )
    sig = RetrySignal(
        reason=RetryReason.QUOTA_PAUSED,
        after=None,
        role="design",
        engines=("codex", "claude"),
    )

    dispatch_mod._handle_retry_signal(sig, "p1", None, task_uuid="t")

    parsed = _parse(capsys.readouterr().out)
    assert set(parsed.engines) == {"claude", "codex"}
    assert "cursor" not in parsed.engines


def test_signal_without_engines_pauses_role_heavy_engines(capsys, monkeypatch):
    """Issue #9694 — empty engines on RetrySignal keeps role heavy pause list."""
    role_engines = {"design": ("codex", "claude", "cursor")}
    monkeypatch.setattr("issuesmith.engine.ROLE_ENGINES", role_engines)
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None, role="design")

    dispatch_mod._handle_retry_signal(sig, "p1", None, task_uuid="t")

    assert set(_parse(capsys.readouterr().out).engines) == set(role_engines["design"])


class _LabelForge:
    """In-memory forge holding one Issue's labels."""

    def __init__(self, labels: set[str]) -> None:
        self.labels = set(labels)

    def issue_get(self, number, fields=None):
        return {"number": number, "labels": [{"name": lb} for lb in sorted(self.labels)]}

    def issue_update(self, number, **kwargs):
        self.labels |= set(kwargs.get("labels_add") or [])
        self.labels -= set(kwargs.get("labels_remove") or [])


def test_retry_signal_adds_waiting_without_queue_state(tmp_path, monkeypatch):
    """Refs #9890 AC8 — quota wait marks waiting on labels only."""

    qdir = tmp_path / "queue"
    qdir.mkdir()
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(qdir))
    state_path = qdir / "issuesmith-queue-state.json"
    ns = "issuesmith"
    forge = _LabelForge({f"{ns}:develop-running"})
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)

    with patch("issuesmith.ops.dispatch.get_forge", return_value=forge):
        dispatch_mod._handle_retry_signal(sig, "p1", 42, task_uuid="t")

    assert f"{ns}:waiting" in forge.labels
    assert f"{ns}:develop-running" in forge.labels
    assert not state_path.exists()


def test_wait_reply_and_stderr_carry_cause(capsys):
    """Refs #10037 AC4 — stderr cause= matches reply reason for slot and quota waits."""
    slot_sig = RetrySignal(
        reason=RetryReason.QUOTA_PAUSED,
        after=None,
        role="design",
        engines=("claude", "codex"),
        cause="route_empty",
    )
    dispatch_mod._handle_retry_signal(slot_sig, "design", None, task_uuid="t-slot")
    slot_captured = capsys.readouterr()
    slot_block = parse_reply_block(slot_captured.out)
    assert slot_block is not None
    assert slot_block.status == "wait_slot"
    assert slot_block.reason == "route_empty"
    assert "cause=route_empty" in slot_captured.err
    assert "wait=slot" in slot_captured.err

    rate_sig = RetrySignal(
        reason=RetryReason.RATE_LIMITED,
        after=datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc),
        role="design",
    )
    dispatch_mod._handle_retry_signal(rate_sig, "design", None, task_uuid="t-rate")
    rate_captured = capsys.readouterr()
    rate_block = parse_reply_block(rate_captured.out)
    assert rate_block is not None
    assert rate_block.status == "wait_quota"
    assert rate_block.reason == "RATE_LIMITED"
    assert "cause=-" in rate_captured.err
    assert "wait=quota" in rate_captured.err


def test_retry_signal_leaves_phase_labels_as_they_are():
    """Refs #9890 — the waiting mark never rewrites phase-axis labels (even redundant ones)."""
    ns = "issuesmith"
    labels = {f"{ns}:design-done", f"{ns}:develop-running", f"{ns}:merge-ready"}
    forge = _LabelForge(set(labels))
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)

    with patch("issuesmith.ops.dispatch.get_forge", return_value=forge):
        dispatch_mod._handle_retry_signal(sig, "p1", 42, task_uuid="t")

    assert forge.labels == labels | {f"{ns}:waiting"}
