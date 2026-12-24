from datetime import datetime, timezone
from pathlib import Path

from ghdag.io.audit import write_rate_limit_audit

from issuesmith.quota_gate import is_github_api_low, read_github_api_state

_NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_RESET = int(_NOW.timestamp()) + 3600
_LIMIT = 5000
_MIN_REMAINING = 100


def _write_audit(path: Path, remaining: int) -> None:
    write_rate_limit_audit(path, remaining=remaining, limit=_LIMIT, reset=_RESET)


def test_is_low_when_remaining_below_min(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, remaining=_MIN_REMAINING - 1)
    state = read_github_api_state(audit)
    assert is_github_api_low(state, _MIN_REMAINING, _NOW) is True


def test_not_low_when_remaining_equals_min(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, remaining=_MIN_REMAINING)
    state = read_github_api_state(audit)
    assert is_github_api_low(state, _MIN_REMAINING, _NOW) is False


def test_read_github_api_state_uses_newest_record(tmp_path):
    audit = tmp_path / "audit.jsonl"
    old_remaining, new_remaining = 500, 10
    _write_audit(audit, remaining=old_remaining)
    _write_audit(audit, remaining=new_remaining)
    state = read_github_api_state(audit)
    assert state is not None
    assert state.remaining == new_remaining