"""Finish an implement step without a commit when the listed tests already pass.

An issue can list tests it repairs (``repairs_tests`` metadata). If another change repaired
them first, the implementer makes no commit. This module decides from git and the JUnit
report, never from the implementer's reply, whether that is a valid finish, and keeps the
record that lets the review step accept the empty diff.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from ghdag.io import atomic_write_json

from issuesmith.config import get_config
from issuesmith.flaky_tests import FlakyTestCase, diagnostic_cases_json
from issuesmith.gates.command import (
    INTERRUPTED_RC,
    CommandStartError,
    finalize_report,
    read_junit_outcomes,
    run_command,
)
from issuesmith.target_checks import TargetChecksError, load_target_checks

logger = logging.getLogger(__name__)

RECORD_VERSION = 1


@dataclass(frozen=True)
class NoChangeCheck:
    accepted: bool
    base_commit: str
    tests: tuple[FlakyTestCase, ...]
    reason: str

    def __post_init__(self) -> None:
        if self.accepted and self.reason:
            raise ValueError("an accepted NoChangeCheck must not have a reason")
        if not self.accepted and not self.reason:
            raise ValueError("a refused NoChangeCheck needs a reason")

    @classmethod
    def ok(cls, base_commit: str, tests: Sequence[FlakyTestCase]) -> "NoChangeCheck":
        return cls(True, base_commit, tuple(tests), "")

    @classmethod
    def refused(
        cls,
        reason: str,
        *,
        base_commit: str = "",
        tests: Sequence[FlakyTestCase] = (),
    ) -> "NoChangeCheck":
        return cls(False, base_commit, tuple(tests), reason)


def _git(worktree: Path, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _rev(worktree: Path, ref: str) -> str:
    rc, out, _ = _git(worktree, "rev-parse", ref)
    return out if rc == 0 else ""


def _check_head_is_base(worktree: Path, base_branch: str) -> tuple[str, str]:
    """Return (head_sha, refusal reason); the reason is empty when HEAD is origin/<base>."""
    remote = f"origin/{base_branch}"
    head, base = _rev(worktree, "HEAD"), _rev(worktree, remote)
    if not head or head != base:
        return head, f"base moved: HEAD {head[:7]} is not {remote} {base[:7]}"
    return head, ""


def check_repaired_tests(
    worktree: Path, base_branch: str, cases: Sequence[FlakyTestCase]
) -> NoChangeCheck:
    tests = tuple(cases)
    rc, out, err = _git(worktree, "status", "--porcelain")
    if rc != 0 or out:
        return NoChangeCheck.refused("worktree has uncommitted changes", tests=tests)

    rc, _, err = _git(worktree, "fetch", "origin", base_branch)
    if rc != 0:
        return NoChangeCheck.refused(
            f"fetch of origin/{base_branch} failed: {_first_line(err)}", tests=tests
        )
    head, problem = _check_head_is_base(worktree, base_branch)
    if problem:
        return NoChangeCheck.refused(problem, base_commit=head, tests=tests)

    no_report = "no JUnit report configured in .issuesmith/checks.yaml"
    try:
        checks = load_target_checks(worktree)
    except TargetChecksError as exc:
        return NoChangeCheck.refused(str(exc), base_commit=head, tests=tests)
    test = checks.test if checks is not None else None
    if test is None or not test.command or test.report != "junit" or not test.report_path:
        return NoChangeCheck.refused(no_report, base_commit=head, tests=tests)

    report = worktree / test.report_path
    report.unlink(missing_ok=True)
    try:
        try:
            rc, _ = run_command(
                worktree,
                test.command,
                extra_env={"ISSUESMITH_FAILED_JUNIT_CASES": diagnostic_cases_json(tests)},
            )
        except CommandStartError as exc:
            return NoChangeCheck.refused(
                f"test command could not start: {_first_line(str(exc))}",
                base_commit=head,
                tests=tests,
            )
        if rc == 124:
            return NoChangeCheck.refused("test command timed out", base_commit=head, tests=tests)
        if rc in INTERRUPTED_RC:
            return NoChangeCheck.refused(
                f"test command interrupted (rc={rc})", base_commit=head, tests=tests
            )
        outcomes = read_junit_outcomes(report)
    finally:
        finalize_report(worktree, test.report_path)

    if outcomes is None:
        return NoChangeCheck.refused(
            f"JUnit report not readable: {test.report_path}", base_commit=head, tests=tests
        )
    still_failing = [c.test_id for c in tests if outcomes.get(c.test_id) in ("failed", "error")]
    missing = [c.test_id for c in tests if c.test_id not in outcomes]
    skipped = [c.test_id for c in tests if outcomes.get(c.test_id) == "skipped"]
    groups = []
    if still_failing:
        groups.append("still failing: " + ", ".join(still_failing))
    if missing:
        groups.append("missing from report: " + ", ".join(missing))
    if skipped:
        groups.append("skipped: " + ", ".join(skipped))
    if groups:
        return NoChangeCheck.refused("; ".join(groups), base_commit=head, tests=tests)
    return NoChangeCheck.ok(head, tests)


def _record_path(issue: int) -> Path:
    return get_config().paths.exec_jsonl.parent / "no-change" / f"{issue}.json"


def write_record(issue: int, check: NoChangeCheck) -> None:
    if not check.accepted:
        raise ValueError("only an accepted check can be recorded")
    path = _record_path(issue)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        path,
        {
            "version": RECORD_VERSION,
            "issue": issue,
            "base_commit": check.base_commit,
            "tests": [{"id": c.test_id, "file": c.file} for c in check.tests],
        },
    )


def clear_record(issue: int) -> None:
    _record_path(issue).unlink(missing_ok=True)


def accepted_for_head(issue: int, worktree: Path, base_branch: str) -> NoChangeCheck:
    path = _record_path(issue)
    if not path.exists():
        return NoChangeCheck.refused(f"no-change record {path} is missing")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("no-change record %s is unreadable: %s", path, exc)
        return NoChangeCheck.refused(f"no-change record {path} is unreadable: {exc}")
    tests: list[FlakyTestCase] = []
    try:
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        version = data.get("version")
        if version != RECORD_VERSION:
            return NoChangeCheck.refused(
                f"no-change record {path} has version {version!r}, expected {RECORD_VERSION}"
            )
        base_commit = data["base_commit"]
        if not isinstance(base_commit, str) or not base_commit:
            raise ValueError("base_commit must be a non-empty string")
        for row in data["tests"]:
            tests.append(FlakyTestCase(test_id=str(row["id"]), file=str(row["file"])))
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("no-change record %s is malformed: %s", path, exc)
        return NoChangeCheck.refused(f"no-change record {path} is malformed: {exc}")
    head, problem = _check_head_is_base(worktree, base_branch)
    if problem:
        return NoChangeCheck.refused(problem, base_commit=head)
    if head != base_commit:
        return NoChangeCheck.refused(
            f"no-change record {path} was made for {base_commit[:7]}, HEAD is {head[:7]}",
            base_commit=head,
        )
    return NoChangeCheck.ok(base_commit, tests)
