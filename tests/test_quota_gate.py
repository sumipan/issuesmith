import json
from datetime import datetime, timezone
from pathlib import Path

from ghdag.io import write_rate_limit_audit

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


def test_read_returns_none_for_missing_file(tmp_path):
    assert read_github_api_state(tmp_path / "missing.jsonl") is None


def test_read_returns_none_without_rate_limit_record(tmp_path):
    audit = tmp_path / "audit.jsonl"
    audit.write_text(json.dumps({"event_type": "other"}) + "\n", encoding="utf-8")
    assert read_github_api_state(audit) is None


def test_read_returns_none_when_record_lacks_limit(tmp_path):
    audit = tmp_path / "audit.jsonl"
    row = {
        "event_type": "github_rate_limit",
        "remaining": 10,
        "reset": _RESET,
        "timestamp": _NOW.isoformat(),
    }
    audit.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert read_github_api_state(audit) is None


def test_read_falls_back_to_older_valid_record(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit, remaining=42)
    with audit.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event_type": "github_rate_limit", "remaining": 1}) + "\n")
    state = read_github_api_state(audit)
    assert state is not None
    assert state.remaining == 42
