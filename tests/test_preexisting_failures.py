"""Preexisting test-failure blocks and JSONL records (#9981)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from issuesmith.preexisting_failures import (
    PreexistingFailure,
    PreexistingReport,
    append_records,
    format_block,
    parse_blocks,
    read_records,
)

_COMMIT = "a" * 40


def _failure(*, test_id: str = "m::t", file: str = "tests/t.py") -> PreexistingFailure:
    return PreexistingFailure(
        test_id=test_id,
        file=file,
        base_commit=_COMMIT,
        command=("python3", "-m", "pytest"),
    )


def test_parse_blocks_rejects_invalid_base_commit_and_keeps_valid_block(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #9981 AC-7."""
    good = PreexistingReport(
        target_repo="org/repo",
        base_branch="main",
        failures=(_failure(),),
    )
    bad = format_block(
        PreexistingReport(
            target_repo="org/repo",
            base_branch="main",
            failures=(
                PreexistingFailure(
                    test_id="x::y",
                    file="",
                    base_commit="abc123",
                    command=("true",),
                ),
            ),
        )
    )
    text = bad + "\n" + format_block(good)
    reports = parse_blocks(text)
    assert len(reports) == 1
    assert reports[0].target_repo == "org/repo"
    assert reports[0].failures[0].test_id == "m::t"
    err = capsys.readouterr().err
    assert "base_commit" in err or "rejected" in err


def test_append_records_dedupes_identical_failure_in_one_call(tmp_path: Path) -> None:
    """Refs #9981 AC-8."""
    failure = _failure()
    report = PreexistingReport(
        target_repo="org/repo",
        base_branch="main",
        failures=(failure,),
    )
    path = tmp_path / "issuesmith-preexisting-failures.jsonl"
    fixed = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    append_records(path, [report, report], issue=9981, step="verify", recorded_at=fixed)
    rows = read_records(path)
    assert len(rows) == 1
    assert rows[0]["issue"] == 9981
    assert rows[0]["test_id"] == "m::t"
    assert rows[0]["base_commit"] == _COMMIT
