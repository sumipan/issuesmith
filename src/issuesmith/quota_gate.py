"""GitHub API rate-limit brake (#3769).

ghdag dispatcher appends a ``github_rate_limit`` record to ``jobs/audit.jsonl`` for each
API response (``X-RateLimit-Remaining`` / ``X-RateLimit-Reset``) via
``ghdag.io.write_rate_limit_audit``; the record kind is stored under ``event_type``.
This module reads the latest record and decides whether the remaining budget is too low
to start new work. ``ForgePort.get_rate_limit()`` is not used because the local forge
returns ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ghdag.io import read_latest_rate_limit

_NOTIFIED_KEY = "github_api_notified"


class _GithubApiNotifiedUnchanged(Exception):
    """Raised from QuotaGate.modify callback when the flag already matches."""


@dataclass(frozen=True)
class GitHubApiState:
    remaining: int
    reset_at: datetime  # UTC (audit.jsonl ``reset`` is UNIX seconds)
    observed_at: datetime


def read_github_api_state(audit_path: Path) -> GitHubApiState | None:
    """Return the latest ``github_rate_limit`` record in audit.jsonl.

    Reads through ``ghdag.io.read_latest_rate_limit``. Returns ``None`` when the file is
    missing or unreadable, or has no valid record. Differences from a local tail scan:
    when the newest record is malformed, the newest valid older record is returned;
    rotated audit files are read too; a record must carry ``limit`` and ``timestamp``
    (both written by ``ghdag.io.write_rate_limit_audit``); the whole file is read
    rather than the tail, and no skip count is logged for this reader.
    """
    try:
        snap = read_latest_rate_limit(Path(audit_path))
    except (OSError, UnicodeDecodeError):
        return None
    if snap is None:
        return None
    try:
        reset_at = datetime.fromtimestamp(snap.reset, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    observed_at = snap.observed_at
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    return GitHubApiState(
        remaining=snap.remaining,
        reset_at=reset_at,
        observed_at=observed_at.astimezone(timezone.utc),
    )


def is_github_api_low(
    state: GitHubApiState | None,
    min_remaining: int,
    now: datetime,
) -> bool:
    """``state`` None → False. ``reset_at`` in the past → False. ``remaining < min_remaining`` → True."""
    if state is None:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if state.reset_at <= now:
        return False
    return state.remaining < min_remaining


def write_github_api_notified(quota_state_path: Path, value: bool) -> bool:
    """Read-modify-write ``resources.github_api_notified`` under the QuotaGate lock.

    Returns True only when the flag actually changed (compare-and-set, so concurrent
    observers report a transition once). Unknown top-level fields are preserved by
    ``QuotaGate.modify()``.
    """
    from ghdag.quota import QuotaGate

    gate = QuotaGate(state_path=quota_state_path)

    def _apply(state: dict) -> None:
        resources = state.get("resources")
        if not isinstance(resources, dict):
            resources = {}
        if bool(resources.get(_NOTIFIED_KEY, False)) == value:
            raise _GithubApiNotifiedUnchanged()
        resources[_NOTIFIED_KEY] = value
        state["resources"] = resources

    try:
        gate.modify(_apply)
    except _GithubApiNotifiedUnchanged:
        return False
    return True
