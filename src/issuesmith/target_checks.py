"""Load target-repo lint/test commands from ``.issuesmith/checks.yaml`` (#8228)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from issuesmith.errors import IssuesmithError
from issuesmith.gate_registry import Violation
from issuesmith.gates.base import ContractInput

CHECKS_RELPATH = Path(".issuesmith/checks.yaml")

_TOP_KEYS = frozenset({"lint", "test"})
_LINT_KEYS = frozenset({"command", "fix_command"})
_TEST_KEYS = frozenset({"command", "report", "report_path"})


class TargetChecksError(IssuesmithError, ValueError):
    """Invalid ``.issuesmith/checks.yaml`` contents."""

    code = "CONFIG_ERROR"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or "fix .issuesmith/checks.yaml per the milestone design",
        )


@dataclass(frozen=True)
class LintChecks:
    command: tuple[str, ...]
    fix_command: tuple[str, ...]


@dataclass(frozen=True)
class TestChecks:
    command: tuple[str, ...]
    report: str
    report_path: str


@dataclass(frozen=True)
class TargetChecks:
    lint: LintChecks
    test: TestChecks


def _checks_file(worktree: Path) -> Path:
    return worktree / CHECKS_RELPATH


def _reject_unknown_keys(
    raw: Mapping[str, Any],
    allowed: frozenset[str],
    prefix: str,
) -> None:
    extra = sorted(set(raw) - allowed)
    if extra:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: {prefix}: unknown key(s): {', '.join(extra)}",
            hint=f"allowed keys under {prefix}: {', '.join(sorted(allowed))}",
        )


def _string_list(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: {field} must be a list of strings",
            hint='use a YAML list, e.g. command: [make, test]',
        )
    out: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, str):
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: {field}[{i}] must be a string",
                hint=f"{field} must be a list of strings only",
            )
        out.append(item)
    return tuple(out)


def _parse_lint(raw: Any) -> LintChecks:
    if raw is None:
        return LintChecks(command=(), fix_command=())
    if not isinstance(raw, Mapping):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: lint must be a mapping",
            hint="lint: {command: [...], fix_command: [...]}",
        )
    _reject_unknown_keys(raw, _LINT_KEYS, "lint")
    command = _string_list(raw.get("command"), field="lint.command")
    fix_command = _string_list(raw.get("fix_command"), field="lint.fix_command")
    return LintChecks(command=command, fix_command=fix_command)


def _parse_test(raw: Any) -> TestChecks:
    if raw is None:
        return TestChecks(command=(), report="", report_path="")
    if not isinstance(raw, Mapping):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: test must be a mapping",
            hint="test: {command: [...], report: junit, report_path: path}",
        )
    _reject_unknown_keys(raw, _TEST_KEYS, "test")
    command = _string_list(raw.get("command"), field="test.command")
    report = ""
    if "report" in raw:
        rep = raw["report"]
        if not isinstance(rep, str):
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: test.report must be a string",
                hint='test.report must be "" or "junit"',
            )
        report = rep.strip()
        if report and report != "junit":
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: test.report must be 'junit' when set",
                hint='use report: junit or omit report',
            )
    report_path = ""
    if "report_path" in raw:
        rp = raw["report_path"]
        if not isinstance(rp, str) or not rp.strip():
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: test.report_path must be a non-empty string",
                hint="set test.report_path to a relative path when report is junit",
            )
        report_path = rp.strip()
        if Path(report_path).is_absolute() or ".." in Path(report_path).parts:
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: test.report_path must be a relative path",
                hint="use a path relative to the worktree root without '..'",
            )
    if bool(report) != bool(report_path):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: test.report and test.report_path "
            "must be set together",
            hint='set both report: junit and report_path: build/junit.xml',
        )
    return TestChecks(command=command, report=report, report_path=report_path)


def load_target_checks(worktree: Path) -> TargetChecks | None:
    """Return declared checks, or ``None`` when the declaration file is absent."""
    path = _checks_file(worktree)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: cannot read file ({exc})",
        ) from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: invalid YAML ({exc})",
            hint="fix YAML syntax in .issuesmith/checks.yaml",
        ) from exc
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: root must be a mapping",
            hint="use top-level keys lint: and test:",
        )
    _reject_unknown_keys(data, _TOP_KEYS, "root")
    return TargetChecks(
        lint=_parse_lint(data.get("lint")),
        test=_parse_test(data.get("test")),
    )


class SkippedGate:
    """Lint/tests gate that skips when the target declares an empty command."""

    derived_allow_paths: list[str]

    def __init__(self, gate_id: str) -> None:
        self._gate_id = gate_id
        self.derived_allow_paths = []

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        print(
            f"[{self._gate_id}] skipped (reason=target_declares_none)",
            file=sys.stderr,
        )
        return []

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp


__all__ = [
    "CHECKS_RELPATH",
    "LintChecks",
    "TestChecks",
    "TargetChecks",
    "TargetChecksError",
    "load_target_checks",
    "SkippedGate",
]
