"""Flaky test tracking issues (#8993)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from issuesmith.flaky_tests import FlakyTestCase, record_flaky_tests

_FIXED = datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc)


class RecordingForge:
    def __init__(self, open_issues: list[dict[str, Any]] | None = None) -> None:
        self.open_issues = list(open_issues or [])
        self.created: list[tuple[str, str]] = []
        self.comments: list[tuple[int, str]] = []
        self.list_fail = False
        self.create_fail = False
        self.comment_fail = False

    def list_all_issues(self, state: str) -> list[dict[str, Any]]:
        if self.list_fail:
            raise RuntimeError("list failed")
        assert state == "open"
        return list(self.open_issues)

    def issue_create(self, title: str, body: str) -> int:
        if self.create_fail:
            raise RuntimeError("create failed")
        number = len(self.open_issues) + 1
        self.open_issues.append({"number": number, "title": title, "body": body})
        self.created.append((title, body))
        return number

    def issue_comment(self, issue: int, body: str) -> dict[str, Any]:
        if self.comment_fail:
            raise RuntimeError("comment failed")
        self.comments.append((issue, body))
        return {"id": 1}

    def get_issue_comments(self, issue: int) -> list[dict[str, Any]]:
        return [{"body": body} for num, body in self.comments if num == issue]


def _cases() -> list[FlakyTestCase]:
    return [
        FlakyTestCase(test_id="tests/x.py::test_one", file="tests/x.py"),
        FlakyTestCase(test_id="tests/x.py::test_two", file="tests/x.py"),
    ]


def test_record_creates_one_issue_per_file() -> None:
    """AC-10 — one open issue per file with YAML, policy, and source metadata."""
    forge = RecordingForge()
    errors = record_flaky_tests(
        _cases(),
        source_issue=8987,
        source_step="p1",
        source_sha="abc123",
        target_repo="sumipan/ghdag",
        base_branch="main",
        occurred_at=_FIXED,
        forge=forge,
    )
    assert errors == []
    assert len(forge.created) == 1
    title, body = forge.created[0]
    assert title == "Remove flaky tests from tests/x.py"
    assert "target_repo: sumipan/ghdag" in body
    assert "base_branch: main" in body
    assert "tests/x.py" in body
    assert "8987" in body
    assert "p1" in body
    assert "abc123" in body
    assert _FIXED.isoformat() in body
    assert "test_one" in body and "test_two" in body
    assert "Do not stabilize" in body or "retries" in body


def test_record_idempotent_when_marker_present() -> None:
    """AC-11 — same marker in open issue body skips create/comment."""
    from issuesmith.flaky_tests import record_marker

    marker = record_marker(
        source_issue=8987,
        source_step="p1",
        source_sha="abc123",
        file_path="tests/x.py",
        test_ids=["tests/x.py::test_one", "tests/x.py::test_two"],
    )
    forge = RecordingForge(
        open_issues=[
            {
                "number": 9,
                "title": "Remove flaky tests from tests/x.py",
                "body": f"<!-- {marker} -->",
            }
        ]
    )
    errors = record_flaky_tests(
        _cases(),
        source_issue=8987,
        source_step="p1",
        source_sha="abc123",
        target_repo="sumipan/ghdag",
        base_branch="main",
        occurred_at=_FIXED,
        forge=forge,
    )
    assert errors == []
    assert forge.created == []
    assert forge.comments == []


def test_record_comments_when_sha_changes() -> None:
    """AC-11 — new source SHA adds one comment on existing title match."""
    forge = RecordingForge(
        open_issues=[
            {
                "number": 9,
                "title": "Remove flaky tests from tests/x.py",
                "body": "no marker yet",
            }
        ]
    )
    errors = record_flaky_tests(
        _cases(),
        source_issue=8987,
        source_step="p1",
        source_sha="newsha",
        target_repo="sumipan/ghdag",
        base_branch="main",
        occurred_at=_FIXED,
        forge=forge,
    )
    assert errors == []
    assert forge.created == []
    assert len(forge.comments) == 1
    assert forge.comments[0][0] == 9


def test_record_idempotent_when_marker_present_in_comment() -> None:
    """AC-11 — same marker in an existing comment skips another comment."""
    from issuesmith.flaky_tests import record_marker

    marker = record_marker(
        source_issue=8987,
        source_step="p1",
        source_sha="abc123",
        file_path="tests/x.py",
        test_ids=["tests/x.py::test_one", "tests/x.py::test_two"],
    )
    forge = RecordingForge(
        open_issues=[
            {
                "number": 9,
                "title": "Remove flaky tests from tests/x.py",
                "body": "no marker here",
            }
        ]
    )
    forge.comments.append((9, f"<!-- {marker} -->"))

    errors = record_flaky_tests(
        _cases(),
        source_issue=8987,
        source_step="p1",
        source_sha="abc123",
        target_repo="sumipan/ghdag",
        base_branch="main",
        occurred_at=_FIXED,
        forge=forge,
    )

    assert errors == []
    assert forge.comments == [(9, f"<!-- {marker} -->")]


def test_record_swallows_forge_errors() -> None:
    """AC-12 — forge failures return errors and do not raise."""
    forge = RecordingForge()
    forge.list_fail = True
    errors = record_flaky_tests(
        _cases(),
        source_issue=1,
        source_step="p1",
        source_sha="s",
        target_repo="sumipan/ghdag",
        base_branch="main",
        occurred_at=_FIXED,
        forge=forge,
    )
    assert len(errors) == 1
    assert "list open issues failed" in errors[0]
