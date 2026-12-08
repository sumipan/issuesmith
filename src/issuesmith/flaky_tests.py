"""Out-of-scope flaky test tracking issues (#8993)."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Protocol, Sequence


@dataclass(frozen=True)
class FlakyTestCase:
    """One flaky test identified by the tests gate (no GitHub I/O)."""

    test_id: str
    file: str


_FAILED_CASES_ENV = "ISSUESMITH_FAILED_JUNIT_CASES"
_MARKER_PREFIX = "flaky-record:"


def normalize_junit_file(root: Path, raw: str | None) -> str | None:
    """Return repo-relative POSIX path for a JUnit file attribute, or None when unusable."""
    if raw is None:
        return None
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in text.split("/"):
        return None
    path = (root / text)
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None
    if not rel or rel.startswith(".."):
        return None
    return rel


def file_in_change_scope(
    file_path: str,
    changed_files: Sequence[str],
    allow_paths: Sequence[str],
) -> bool:
    """True when ``file_path`` matches changed files exactly or any allow_paths glob."""
    if file_path in changed_files:
        return True
    return any(fnmatch(file_path, pat) for pat in allow_paths)


def diagnostic_cases_json(cases: Sequence[FlakyTestCase]) -> str:
    """Build sorted JSON for ``ISSUESMITH_FAILED_JUNIT_CASES``."""
    rows = sorted(
        ({"id": c.test_id, "file": c.file} for c in cases),
        key=lambda row: (row["id"], row["file"]),
    )
    return json.dumps(rows, separators=(",", ":"))


def record_marker(
    *,
    source_issue: int,
    source_step: str,
    source_sha: str,
    file_path: str,
    test_ids: Sequence[str],
) -> str:
    """Deterministic marker id for one file + test set at one source commit."""
    payload = (
        f"{source_issue}\n{source_step}\n{source_sha}\n{file_path}\n"
        + "\n".join(sorted(test_ids))
    )
    digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
    return f"{_MARKER_PREFIX}{digest}"


def _marker_html(marker: str) -> str:
    return f"<!-- {marker} -->"


def _body_has_marker(body: str, marker: str) -> bool:
    return marker in body


def _comment_has_marker(comments: Sequence[Mapping[str, Any]], marker: str) -> bool:
    for item in comments:
        text = str(item.get("body") or "")
        if marker in text:
            return True
    return False


class _ForgeLike(Protocol):
    def list_all_issues(self, state: str) -> list[dict[str, Any]]: ...

    def issue_create(self, title: str, body: str) -> int: ...

    def issue_comment(self, issue: int, body: str) -> dict[str, Any]: ...

    def get_issue_comments(self, issue: int) -> list[dict[str, Any]]: ...


def _group_by_file(cases: Sequence[FlakyTestCase]) -> dict[str, list[FlakyTestCase]]:
    grouped: dict[str, list[FlakyTestCase]] = {}
    for case in cases:
        grouped.setdefault(case.file, []).append(case)
    return grouped


def record_flaky_tests(
    cases: Sequence[FlakyTestCase],
    *,
    source_issue: int,
    source_step: str,
    source_sha: str,
    target_repo: str,
    base_branch: str,
    occurred_at: datetime,
    forge: Any,
) -> list[str]:
    """Best-effort tracking issues for flaky tests; returns non-fatal error strings."""
    if not cases:
        return []

    from issuesmith.config import get_config

    lang = get_config().language
    errors: list[str] = []
    client: _ForgeLike = forge

    try:
        open_issues = client.list_all_issues("open")
    except Exception as exc:
        return [f"list open issues failed: {exc}"]

    grouped = _group_by_file(cases)
    for file_path, file_cases in sorted(grouped.items()):
        test_ids = sorted({c.test_id for c in file_cases})
        marker = record_marker(
            source_issue=source_issue,
            source_step=source_step,
            source_sha=source_sha,
            file_path=file_path,
            test_ids=test_ids,
        )
        marker_tag = _marker_html(marker)
        title = lang.message("flaky_tests.issue_title", file=file_path)

        existing: dict[str, Any] | None = None
        for issue in open_issues:
            if str(issue.get("title") or "") == title:
                existing = issue
                break

        body_template = lang.message(
            "flaky_tests.issue_body",
            target_repo=target_repo,
            base_branch=base_branch,
            file=file_path,
            source_issue=source_issue,
            source_step=source_step,
            source_sha=source_sha,
            occurred_at=occurred_at.isoformat(),
            test_ids="\n".join(f"- `{tid}`" for tid in test_ids),
            marker=marker_tag,
            deps_heading=lang.sections["dependencies"],
            background_heading=lang.sections["background"],
            design_heading=lang.sections["design"],
            ac_heading=lang.sections["acceptance_criteria"],
        )
        comment_template = lang.message(
            "flaky_tests.record_comment",
            source_issue=source_issue,
            source_step=source_step,
            source_sha=source_sha,
            occurred_at=occurred_at.isoformat(),
            test_ids="\n".join(f"- `{tid}`" for tid in test_ids),
            marker=marker_tag,
        )

        if existing is None:
            try:
                client.issue_create(title, body_template)
            except Exception as exc:
                errors.append(f"create issue for {file_path}: {exc}")
                print(f"flaky_tests: create failed for {file_path}: {exc}", file=sys.stderr)
            continue

        issue_number = int(existing.get("number") or existing.get("id") or 0)
        existing_body = str(existing.get("body") or "")
        if _body_has_marker(existing_body, marker):
            continue
        try:
            comments = client.get_issue_comments(issue_number)
        except Exception as exc:
            errors.append(f"list comments on #{issue_number} for {file_path}: {exc}")
            print(
                f"flaky_tests: comment listing failed on #{issue_number}: {exc}",
                file=sys.stderr,
            )
            continue
        if _comment_has_marker(comments, marker):
            continue
        try:
            client.issue_comment(issue_number, comment_template)
        except Exception as exc:
            errors.append(f"comment on #{issue_number} for {file_path}: {exc}")
            print(
                f"flaky_tests: comment failed on #{issue_number}: {exc}",
                file=sys.stderr,
            )
    return errors
