"""Configurable lint/tests gates driven by issuesmith.yaml commands (#7788)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Sequence, TypeVar
from urllib.parse import unquote

from issuesmith.errors import IssuesmithError
from issuesmith.flaky_tests import (
    FlakyTestCase,
    diagnostic_cases_json,
    normalize_junit_file,
)
from issuesmith.gate_registry import Violation
from issuesmith.gates.base import ContractInput
from issuesmith.gitcmd import nul_fields

logger = logging.getLogger(__name__)

T = TypeVar("T")

_OUTPUT_TAIL = 2000
_PYTEST_TIMEOUT_DEFAULT_SEC = 1500.0
INTERRUPTED_RC: frozenset[int] = frozenset({143, 137, -15, -9})
_SETUP_COMMAND_FAILURE_RULE_ID = ".".join(("setup", "command_failure"))


@dataclass(frozen=True)
class BaselineUnavailable:
    reason: str


def _first_line(text: str) -> str:
    return text.strip().split("\n", 1)[0]


class CommandStartError(IssuesmithError, RuntimeError):
    """The configured command or python_bin launcher could not be started."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or "check PATH and the command argv",
        )


def run_command(
    root: Path,
    argv: Sequence[str],
    *,
    python_root: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run ``argv`` with cwd=root; return (exit code, combined stdout+stderr)."""
    resolve_root = python_root if python_root is not None else root
    from issuesmith.target_checks import child_env, ensure_setup

    setup_dirs = ensure_setup(resolve_root)
    env = child_env(os.environ, setup_dirs)
    if extra_env:
        env.update(extra_env)
    env.pop("ISSUESMITH_CONFIG", None)
    limit = _command_timeout_sec()
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            cwd=str(root),
            env=env,
            timeout=limit,
        )
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") if isinstance(exc.stdout, str) else (
            (exc.stdout or b"").decode(errors="replace")
        )
        tail = partial[-_OUTPUT_TAIL:]
        return 124, f"command timed out after {limit:.0f} s\n{tail}"
    except OSError as exc:
        raise CommandStartError(
            f"command could not be started: {argv!r}: {exc}",
            hint="check PATH and the command argv",
        ) from exc
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output


def _junit_failed_testcases(path: Path) -> list[tuple[str, str | None]] | None:
    """Parse JUnit XML; return failing (test_id, file attribute) or None when unreadable."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    seen: set[str] = set()
    rows: list[tuple[str, str | None]] = []
    for elem in root.iter("testcase"):
        if elem.find("failure") is None and elem.find("error") is None:
            continue
        name = (elem.get("name") or "").strip()
        if not name:
            continue
        classname = (elem.get("classname") or "").strip()
        test_id = f"{classname}::{name}" if classname else name
        if test_id in seen:
            continue
        seen.add(test_id)
        file_attr = (elem.get("file") or "").strip() or None
        rows.append((test_id, file_attr))
    return rows


_OUTCOME_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


def read_junit_outcomes(path: Path) -> dict[str, str] | None:
    """Map each test id to passed/failed/error/skipped; None when the XML is unreadable.

    When an id appears more than once the worst outcome wins (error > failed > skipped > passed).
    """
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError):
        return None
    outcomes: dict[str, str] = {}
    for elem in root.iter("testcase"):
        name = (elem.get("name") or "").strip()
        if not name:
            continue
        classname = (elem.get("classname") or "").strip()
        test_id = f"{classname}::{name}" if classname else name
        if elem.find("error") is not None:
            outcome = "error"
        elif elem.find("failure") is not None:
            outcome = "failed"
        elif elem.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        prev = outcomes.get(test_id)
        if prev is None or _OUTCOME_RANK[outcome] > _OUTCOME_RANK[prev]:
            outcomes[test_id] = outcome
    return outcomes


def read_junit_failed_ids(path: Path) -> list[str] | None:
    """Parse JUnit XML at ``path``; return failing test IDs or None when unreadable."""
    rows = _junit_failed_testcases(path)
    if rows is None:
        return None
    return [test_id for test_id, _ in rows]


def read_junit_failed_files(path: Path) -> dict[str, str] | None:
    """Map failing test IDs to non-empty JUnit ``file`` attributes, or None when unreadable."""
    rows = _junit_failed_testcases(path)
    if rows is None:
        return None
    return {
        test_id: file_attr
        for test_id, file_attr in rows
        if file_attr
    }


def read_junit_test_files(path: Path) -> dict[str, str] | None:
    """Map every JUnit test ID to its file, or None for unreadable/ambiguous XML."""
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError):
        return None
    result: dict[str, str] = {}
    for elem in root.iter("testcase"):
        name = (elem.get("name") or "").strip()
        file_attr = (elem.get("file") or "").strip()
        if not name or not file_attr:
            continue
        classname = (elem.get("classname") or "").strip()
        test_id = f"{classname}::{name}" if classname else name
        previous = result.get(test_id)
        if previous is not None and previous != file_attr:
            return None
        result[test_id] = file_attr
    return result


def _command_timeout_sec() -> float:
    return _PYTEST_TIMEOUT_DEFAULT_SEC


def _interrupted_violation(rc: int) -> Violation:
    return Violation(
        rule_id="tests.interrupted",
        severity="fail",
        message=(
            f"pytest interrupted by external signal (rc={rc}, SIGTERM/SIGKILL);"
            " not a test failure"
        ),
        location=None,
        auto_fixable=False,
        fix_hint="Rerun only; do not modify code",
    )


def _tail(output: str) -> str:
    return output[-_OUTPUT_TAIL:]


def _setup_failure_violation_if_branch_broke_setup(
    root: Path,
    base_branch: str,
    exc: Exception,
) -> Violation | None:
    """Return a setup.command_failure violation when branch changes broke setup."""
    from issuesmith.gates.worktree import changed_files
    from issuesmith.target_checks import TargetSetupError, load_target_checks

    if not isinstance(exc, TargetSetupError):
        return None
    try:
        declared = load_target_checks(root)
    except Exception:
        return None
    if declared is None:
        return None
    setup_inputs = declared.setup.inputs
    if not setup_inputs:
        return None
    try:
        changed = changed_files(root, base_branch)
    except Exception:
        return None
    matched = sorted(inp for inp in setup_inputs if inp in changed)
    if not matched:
        return None
    if len(matched) == 1:
        fix_hint = f"Fix the setup command or correct changes to {matched[0]}"
    else:
        joined = ", ".join(matched)
        fix_hint = f"Fix the setup command or correct changes to setup inputs: {joined}"
    return Violation(
        rule_id=_SETUP_COMMAND_FAILURE_RULE_ID,
        severity="fail",
        message=_tail(str(exc)),
        location=None,
        auto_fixable=False,
        fix_hint=fix_hint,
    )


def _raise_or_violations_from_setup(
    root: Path,
    base_branch: str,
    exc: Exception,
) -> list[Violation]:
    violation = _setup_failure_violation_if_branch_broke_setup(root, base_branch, exc)
    if violation is not None:
        return [violation]
    raise exc


def _is_tracked(root: Path, rel: str) -> bool:
    proc = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        capture_output=True,
        check=False,
        cwd=str(root),
    )
    return proc.returncode == 0


def _prepare_report(root: Path, rel: str) -> None:
    path = root / rel
    if path.is_file():
        path.unlink()


def finalize_report(root: Path, rel: str) -> None:
    if rel and not _is_tracked(root, rel):
        (root / rel).unlink(missing_ok=True)


def _baseline_ref(root: Path, base_branch: str) -> str:
    """Return merge-base of HEAD and origin/<base>, or origin/<base> when unavailable."""
    remote = f"origin/{base_branch}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "HEAD", remote],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if sha:
                return sha
    except Exception as exc:
        logger.warning(
            "git merge-base HEAD %s failed in %s; using %s as baseline: %s",
            remote,
            root,
            remote,
            exc,
        )
    return remote


def _baseline_commit(root: Path, base_branch: str) -> str | None:
    """Return the commit object id for the baseline ref, or None when unresolvable."""
    ref = _baseline_ref(root, base_branch)
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _file_exists_at_ref(root: Path, ref: str, rel: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{ref}:{rel}"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _junit_all_testcase_ids(path: Path) -> set[str] | None:
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError):
        return None
    seen: set[str] = set()
    for elem in root.iter("testcase"):
        name = (elem.get("name") or "").strip()
        if not name:
            continue
        classname = (elem.get("classname") or "").strip()
        test_id = f"{classname}::{name}" if classname else name
        seen.add(test_id)
    return seen


def _run_on_baseline(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
    worker: Callable[[Path], T | BaselineUnavailable],
    *,
    extra_env: Mapping[str, str] | None = None,
) -> T | BaselineUnavailable:
    """Run ``command`` on a detached baseline worktree; pass its root to ``worker``."""
    tmp = tempfile.mkdtemp(dir=str(root.parent))
    baseline_ref = _baseline_ref(root, base_branch)
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", tmp, baseline_ref],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()
            first = _first_line(err)
            detail = first if first else "unknown"
            return BaselineUnavailable(f"worktree add failed: {detail}")
        wt = Path(tmp)
        _prepare_report(wt, report_path)
        try:
            rc, _ = run_command(
                wt, command, python_root=root, extra_env=extra_env
            )
        except CommandStartError as exc:
            return BaselineUnavailable(
                f"command could not be started: {_first_line(str(exc))}"
            )
        if rc in INTERRUPTED_RC:
            return BaselineUnavailable(f"command interrupted (rc={rc})")
        report = wt / report_path
        if report_path and not report.is_file():
            return BaselineUnavailable(
                f"report not found: {report_path} (rc={rc})"
            )
        out = worker(wt)
        if isinstance(out, BaselineUnavailable):
            return out
        return out
    except Exception as exc:
        return BaselineUnavailable(
            f"unexpected error: {type(exc).__name__}: {_first_line(str(exc))}"
        )
    finally:
        subprocess.run(
            ["git", "-C", str(root), "worktree", "remove", "--force", tmp],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(root), "worktree", "prune"],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(tmp, ignore_errors=True)


def _baseline_junit_failed(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
    *,
    head_cases: Sequence[FlakyTestCase] = (),
) -> set[str] | BaselineUnavailable:
    """Return full test IDs (including parameters) failing on the baseline ref, or unavailable with reason."""

    baseline_ref = _baseline_ref(root, base_branch)
    on_base = [
        case
        for case in head_cases
        if _file_exists_at_ref(root, baseline_ref, case.file)
    ]
    if head_cases and not on_base:
        return set()

    if not head_cases:
        def worker_legacy(wt: Path) -> set[str] | BaselineUnavailable:
            report = wt / report_path
            ids = read_junit_failed_ids(report)
            if ids is None:
                return BaselineUnavailable(f"report unreadable: {report_path}")
            return set(ids)

        return _run_on_baseline(
            root, base_branch, command, report_path, worker_legacy
        )

    requested_ids = {case.test_id for case in on_base}
    extra_env = {
        "ISSUESMITH_FAILED_JUNIT_CASES": diagnostic_cases_json(on_base),
    }

    def worker(wt: Path) -> set[str] | BaselineUnavailable:
        report = wt / report_path
        ran_ids = _junit_all_testcase_ids(report)
        if ran_ids is None:
            return BaselineUnavailable(f"report unreadable: {report_path}")
        if not requested_ids <= ran_ids:
            missing = ", ".join(sorted(requested_ids - ran_ids))
            return BaselineUnavailable(
                f"requested tests not in report: {missing}"
            )
        ids = read_junit_failed_ids(report)
        if ids is None:
            return BaselineUnavailable(f"report unreadable: {report_path}")
        return set(ids)

    return _run_on_baseline(
        root,
        base_branch,
        command,
        report_path,
        worker,
        extra_env=extra_env,
    )


def _sarif_normalize_uri(uri: str, root: Path) -> str:
    raw = uri.strip()
    if not raw.startswith("file://"):
        return raw
    path = Path(unquote(raw[7:]))
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return raw


def _parse_sarif_results(
    path: Path,
    root: Path,
) -> tuple[Counter[tuple[str, str, str]], dict[tuple[str, str, str], int]] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    runs = data.get("runs")
    if not isinstance(runs, list):
        return None
    counts: Counter[tuple[str, str, str]] = Counter()
    start_lines: dict[tuple[str, str, str], int] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        results = run.get("results")
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            # Keep results lacking ruleId / location (empty key parts) so they
            # still count as violations instead of being silently dropped.
            rule_id = str(item.get("ruleId") or "").strip()
            locs = item.get("locations")
            loc0 = locs[0] if isinstance(locs, list) and locs else None
            phys = loc0.get("physicalLocation") if isinstance(loc0, dict) else None
            if not isinstance(phys, dict):
                phys = {}
            art = phys.get("artifactLocation")
            uri = str(art.get("uri") or "").strip() if isinstance(art, dict) else ""
            if uri:
                uri = _sarif_normalize_uri(uri, root)
            region = phys.get("region")
            start_line = 1
            if isinstance(region, dict):
                try:
                    start_line = int(region.get("startLine") or 1)
                except (TypeError, ValueError):
                    start_line = 1
            msg_obj = item.get("message")
            message = ""
            if isinstance(msg_obj, dict):
                message = str(msg_obj.get("text") or "").strip()
            key = (rule_id, uri, message)
            counts[key] += 1
            start_lines.setdefault(key, start_line)
    return counts, start_lines


def read_sarif_results(path: Path, root: Path) -> Counter[tuple[str, str, str]] | None:
    """Parse SARIF at ``path``; multiset of (ruleId, uri, message.text) keys."""
    parsed = _parse_sarif_results(path, root)
    if parsed is None:
        return None
    return parsed[0]


def _baseline_sarif_results(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
) -> Counter[tuple[str, str, str]] | BaselineUnavailable:

    def worker(wt: Path) -> Counter[tuple[str, str, str]] | BaselineUnavailable:
        parsed = read_sarif_results(wt / report_path, wt)
        if parsed is None:
            return BaselineUnavailable(f"report unreadable: {report_path}")
        return parsed

    return _run_on_baseline(root, base_branch, command, report_path, worker)


class CommandLintGate:
    """Run a configured lint command; optional fix_command for auto-fix."""

    def __init__(
        self,
        worktree_path: Path,
        command: Sequence[str],
        fix_command: Sequence[str] = (),
        *,
        base_branch: str = "main",
        report: str = "",
        report_path: str = "",
    ) -> None:
        self._root = worktree_path
        self._command = tuple(command)
        self._fix_command = tuple(fix_command)
        self._base = base_branch
        self._report = (report or "").strip()
        self._report_path = (report_path or "").strip()

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        if self._report == "sarif" and self._report_path:
            return self._check_sarif()
        return self._check_exit_code()

    def _check_exit_code(self) -> list[Violation]:
        try:
            rc, output = run_command(self._root, self._command)
        except Exception as exc:
            return _raise_or_violations_from_setup(self._root, self._base, exc)
        if rc == 0:
            return []
        if rc == 124:
            return [Violation(
                rule_id="lint.command_timeout",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]
        auto_fixable = bool(self._fix_command)
        return [Violation(
            rule_id="lint.command_failure",
            severity="fail",
            message=_tail(output),
            location=None,
            auto_fixable=auto_fixable,
            fix_hint="Re-run lint fix command" if auto_fixable else None,
        )]

    def _check_sarif(self) -> list[Violation]:
        _prepare_report(self._root, self._report_path)
        try:
            try:
                rc, output = run_command(self._root, self._command)
            except Exception as exc:
                return _raise_or_violations_from_setup(self._root, self._base, exc)
            return self._judge_sarif(rc, output)
        finally:
            finalize_report(self._root, self._report_path)

    def _judge_sarif(self, rc: int, output: str) -> list[Violation]:
        if rc == 0:
            return []
        if rc == 124:
            return [Violation(
                rule_id="lint.command_timeout",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]
        report = self._root / self._report_path
        parsed = _parse_sarif_results(report, self._root)
        if parsed is None or not parsed[0]:
            auto_fixable = bool(self._fix_command)
            return [Violation(
                rule_id="lint.command_failure",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=auto_fixable,
                fix_hint="Re-run lint fix command" if auto_fixable else None,
            )]
        head, start_lines = parsed
        baseline = _baseline_sarif_results(
            self._root,
            self._base,
            self._command,
            self._report_path,
        )
        baseline_unavailable = isinstance(baseline, BaselineUnavailable)
        if isinstance(baseline, BaselineUnavailable):
            new = head
        elif baseline is None:
            new = head
        else:
            new = head - baseline
        if not new:
            return []

        lines_out: list[str] = []
        for rule_id, uri, text in sorted(new):
            line = start_lines.get((rule_id, uri, text), 1)
            entry = f"{uri}:{line}: {rule_id} {text}"
            lines_out.extend([entry] * new[(rule_id, uri, text)])
        message = "\n".join(lines_out)
        if baseline_unavailable and isinstance(baseline, BaselineUnavailable):
            message += f"\nbaseline unavailable: {baseline.reason}"
        auto_fixable = bool(self._fix_command)
        return [Violation(
            rule_id="lint.command_failure",
            severity="fail",
            message=message,
            location=None,
            auto_fixable=auto_fixable,
            fix_hint="Re-run lint fix command" if auto_fixable else None,
        )]

    def fix(self, inp: ContractInput) -> ContractInput:
        if not self._fix_command:
            return inp
        from issuesmith.repair import AutoFixIncomplete

        fix_rc, fix_output = run_command(self._root, self._fix_command)
        remaining = self.check(inp.body, inp.labels)
        if fix_rc == 0 and not remaining:
            return inp
        if fix_rc != 0 and not remaining:
            remaining = [
                Violation(
                    rule_id="lint.command_failure",
                    severity="fail",
                    message=f"fix_command exited with {fix_rc}\n{_tail(fix_output)}",
                    location=None,
                    auto_fixable=False,
                    fix_hint=None,
                )
            ]
        remaining = [
            replace(v, auto_fixable=False, fix_hint=None) for v in remaining
        ]
        raise AutoFixIncomplete(remaining)


class CommandTestsGate:
    """Run a configured test command; optional JUnit report for per-test failures."""

    def __init__(
        self,
        worktree_path: Path,
        base_branch: str,
        command: Sequence[str],
        report: str = "",
        report_path: str = "",
        allow_paths: Sequence[str] = (),
    ) -> None:
        self._root = worktree_path
        self._base = base_branch
        self._command = tuple(command)
        self._report = (report or "").strip()
        self._report_path = (report_path or "").strip()
        self._allow_paths = list(allow_paths)
        # Side product of check() (#3756): tests allowed for repair beyond allow_paths.
        self.derived_allow_paths: list[str] = []
        # Populated by check() when out-of-scope flaky tests are detected (#8993).
        self.flaky_tests: list[FlakyTestCase] = []
        # Populated when failures are already present on the base branch (#9981).
        self.preexisting_failures: list = []

    def _derive(self, new_ids: list[str]) -> list[str]:
        from issuesmith.config import get_config
        from issuesmith.gates import worktree as _wt

        derived_allow = get_config().derived_allow
        if not new_ids:
            return []
        report = self._root / self._report_path
        id_to_file = read_junit_failed_files(report) or {}
        files = sorted({id_to_file[tid] for tid in new_ids if tid in id_to_file})
        try:
            changed = _wt.changed_files(self._root, self._base)
        except Exception:
            changed = []
        tests = _wt.derive_static_test_allow_paths(
            self._root, self._base, files, changed, self._allow_paths
        )
        ledger_candidates: list[str] = []
        dirs_seen: set[str] = set()
        for rel in files:
            parent = str(Path(rel).parent).replace("\\", "/")
            if parent in dirs_seen:
                continue
            dirs_seen.add(parent)
            prefix = "" if parent in ("", ".") else f"{parent}/"
            proc = subprocess.run(
                [
                    "git",
                    "ls-tree",
                    "-z",
                    "--name-only",
                    f"origin/{self._base}",
                    "--",
                    prefix or ".",
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(self._root),
            )
            if proc.returncode != 0:
                continue
            plen = len(prefix)
            for path in nul_fields(proc.stdout):
                if not path.startswith(prefix):
                    continue
                if "/" in path[plen:]:
                    continue
                ledger_candidates.append(path)
        ledgers = _wt.derive_static_ledger_allow_paths(
            self._root,
            self._base,
            ledger_candidates,
            self._allow_paths,
            derived_allow.ledger_globs,
        )
        return sorted(set(tests) | set(ledgers))

    def _run_cmd(
        self,
        *,
        extra_env: Mapping[str, str] | None = None,
        prepare_report: bool = True,
    ) -> tuple[int, str]:
        if (
            prepare_report
            and self._report == "junit"
            and self._report_path
        ):
            _prepare_report(self._root, self._report_path)
        return run_command(self._root, self._command, extra_env=extra_env)

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        self.derived_allow_paths = []
        self.flaky_tests = []
        self.preexisting_failures = []
        try:
            rc, output = self._run_cmd()
        except Exception as exc:
            return _raise_or_violations_from_setup(self._root, self._base, exc)
        try:
            if self._report == "junit" and self._report_path:
                return self._judge_junit(rc, output)
            return self._judge_exit_code(rc, output)
        finally:
            if self._report == "junit" and self._report_path:
                finalize_report(self._root, self._report_path)

    def _judge_exit_code(self, rc: int, output: str) -> list[Violation]:
        if rc == 0:
            return []
        if rc in INTERRUPTED_RC:
            return [_interrupted_violation(rc)]
        if rc == 124:
            return [Violation(
                rule_id="tests.command_timeout",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]
        return [Violation(
            rule_id="tests.command_failure",
            severity="fail",
            message=_tail(output),
            location=None,
            auto_fixable=False,
            fix_hint="Fix failing tests before proceeding",
        )]

    def _judge_junit(self, rc: int, output: str) -> list[Violation]:
        if rc == 0:
            return []
        if rc in INTERRUPTED_RC:
            return [_interrupted_violation(rc)]
        if rc == 124:
            return [Violation(
                rule_id="tests.command_timeout",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        report = self._root / self._report_path
        ids = read_junit_failed_ids(report)
        if ids is None or not ids:
            if not report.is_file():
                reason = (
                    f"junit report not found: {self._report_path} (rc={rc})"
                )
            elif ids is None:
                reason = (
                    f"junit report unreadable: {self._report_path} (rc={rc})"
                )
            else:
                reason = (
                    "junit report has no failed testcase:"
                    f" {self._report_path} (rc={rc})"
                )
            return [Violation(
                rule_id="tests.command_failure",
                severity="fail",
                message=f"{_tail(output)}\n{reason}",
                location=None,
                auto_fixable=False,
                fix_hint="Fix failing tests before proceeding",
            )]

        from issuesmith.flaky_tests import file_in_change_scope, normalize_junit_file
        from issuesmith.gates.worktree import changed_files

        id_to_file = read_junit_failed_files(report) or {}
        head_cases: list[FlakyTestCase] = []
        for test_id in ids:
            raw_file = id_to_file.get(test_id)
            norm = normalize_junit_file(self._root, raw_file)
            if norm is not None:
                head_cases.append(FlakyTestCase(test_id=test_id, file=norm))

        baseline_failed = _baseline_junit_failed(
            self._root,
            self._base,
            self._command,
            self._report_path,
            head_cases=head_cases,
        )
        baseline_unavailable = isinstance(baseline_failed, BaselineUnavailable)
        baseline_set = (
            baseline_failed if isinstance(baseline_failed, set) else None
        )
        baseline_reason = (
            baseline_failed.reason
            if isinstance(baseline_failed, BaselineUnavailable)
            else ""
        )

        new_ids: list[str] = []
        preexisting_ids: list[str] = []
        for test_id in ids:
            if (
                baseline_set is not None
                and test_id in baseline_set
            ):
                preexisting_ids.append(test_id)
            else:
                new_ids.append(test_id)

        if preexisting_ids and not baseline_unavailable:
            base_commit = _baseline_commit(self._root, self._base)
            if base_commit:
                from issuesmith.preexisting_failures import PreexistingFailure

                recorded: list[PreexistingFailure] = []
                for test_id in preexisting_ids:
                    raw_file = id_to_file.get(test_id)
                    norm = normalize_junit_file(self._root, raw_file)
                    recorded.append(
                        PreexistingFailure(
                            test_id=test_id,
                            file=norm or "",
                            base_commit=base_commit,
                            command=self._command,
                        )
                    )
                self.preexisting_failures = recorded

        if not new_ids:
            return []
        try:
            changed = changed_files(self._root, self._base)
        except Exception:
            changed = []

        in_scope_failures: list[str] = []
        out_of_scope_cases: list[FlakyTestCase] = []
        for test_id in new_ids:
            raw_file = id_to_file.get(test_id)
            norm = normalize_junit_file(self._root, raw_file)
            if norm is None:
                in_scope_failures.append(test_id)
                continue
            if file_in_change_scope(norm, changed, self._allow_paths):
                in_scope_failures.append(test_id)
            else:
                out_of_scope_cases.append(FlakyTestCase(test_id=test_id, file=norm))

        flaky_ids: list[str] = []
        diagnostic_failed: list[str] = []
        if out_of_scope_cases:
            diagnostic_failed = self._diagnose_out_of_scope(out_of_scope_cases)
            flaky_ids = [
                c.test_id
                for c in out_of_scope_cases
                if c.test_id not in diagnostic_failed
            ]
            self.flaky_tests = [
                c for c in out_of_scope_cases if c.test_id in flaky_ids
            ]

        out_scope_failed = set(diagnostic_failed)
        junit_failure_ids = sorted(
            set(in_scope_failures) | out_scope_failed
        )

        if not junit_failure_ids and not flaky_ids:
            return []

        if junit_failure_ids:
            self.derived_allow_paths = self._derive(junit_failure_ids)

        fix_hint = "Fix failing tests before proceeding"
        if preexisting_ids:
            fix_hint += (
                f"; preexisting on origin/{self._base} (non-blocking):"
                f" {', '.join(preexisting_ids)}"
            )

        violations: list[Violation] = []
        for test_id in flaky_ids:
            case = next(c for c in out_of_scope_cases if c.test_id == test_id)
            violations.append(Violation(
                rule_id="tests.flaky",
                severity="warn",
                message=(
                    f"{test_id} (flaky: passed on one diagnostic rerun; file={case.file})"
                ),
                location=test_id,
                auto_fixable=False,
                fix_hint=None,
            ))
        case_by_id = {c.test_id: c for c in out_of_scope_cases}
        for test_id in junit_failure_ids:
            message = test_id
            if baseline_unavailable and test_id in in_scope_failures:
                message += f" baseline unavailable: {baseline_reason}"
            elif baseline_unavailable and test_id in out_scope_failed:
                case = case_by_id[test_id]
                message = (
                    f"{test_id} (out of change scope; still failing on rerun;"
                    f" base could not be checked: {baseline_reason};"
                    f" file={case.file})"
                )
            violations.append(Violation(
                rule_id="tests.junit_failure",
                severity="fail",
                message=message,
                location=test_id,
                auto_fixable=False,
                fix_hint=fix_hint,
            ))
        return violations

    def _diagnose_out_of_scope(
        self, cases: list[FlakyTestCase]
    ) -> list[str]:
        """Rerun test command once for out-of-scope cases; return still-failing IDs."""
        target_ids = {c.test_id for c in cases}
        extra_env = {
            "ISSUESMITH_FAILED_JUNIT_CASES": diagnostic_cases_json(cases),
        }
        _prepare_report(self._root, self._report_path)
        try:
            rc, _ = self._run_cmd(extra_env=extra_env, prepare_report=False)
        except CommandStartError:
            return sorted(target_ids)
        if rc in INTERRUPTED_RC or rc == 124:
            return sorted(target_ids)
        report = self._root / self._report_path
        rerun_ids = read_junit_failed_ids(report)
        if rerun_ids is None:
            return sorted(target_ids)
        rerun_files = read_junit_test_files(report)
        if rerun_files is None:
            return sorted(target_ids)
        inconclusive = {
            case.test_id
            for case in cases
            if normalize_junit_file(self._root, rerun_files.get(case.test_id))
            != case.file
        }
        if rc == 0:
            return sorted(inconclusive)
        rerun_failed = set(rerun_ids)
        still_failing = {
            test_id
            for test_id in target_ids
            if test_id in rerun_failed
        } | inconclusive
        return sorted(still_failing)

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp
