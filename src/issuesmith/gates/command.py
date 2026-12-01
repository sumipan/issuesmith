"""Configurable lint/tests gates driven by issuesmith.yaml commands (#7788)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence, TypeVar
from urllib.parse import unquote

from issuesmith.errors import IssuesmithError
from issuesmith.gate_registry import Violation
from issuesmith.gates.base import ContractInput

T = TypeVar("T")

_OUTPUT_TAIL = 2000
_PYTEST_TIMEOUT_ENV = "ISSUESMITH_PYTEST_TIMEOUT_SEC"
_PYTEST_TIMEOUT_DEFAULT_SEC = 1500.0
_INTERRUPTED_RC: frozenset[int] = frozenset({143, 137, -15, -9})
_LINT_NO_AUTOFIX_RULES: frozenset[str] = frozenset({"F401", "F811", "F841"})


class CommandStartError(IssuesmithError, RuntimeError):
    """The configured command or python_bin launcher could not be started."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or "check PATH and the command argv",
        )


def _func_id(test_id: str) -> str:
    return re.sub(r"\[.*\]$", "", test_id)


def run_command(
    root: Path,
    argv: Sequence[str],
    *,
    python_root: Path | None = None,
) -> tuple[int, str]:
    """Run ``argv`` with cwd=root; return (exit code, combined stdout+stderr)."""
    env = dict(os.environ)
    env.pop("ISSUESMITH_CONFIG", None)
    resolve_root = python_root if python_root is not None else root
    from issuesmith.target_checks import ensure_setup

    setup_dirs = ensure_setup(resolve_root)
    path_prefixes = [str(d) for d in setup_dirs]
    if path_prefixes:
        env["PATH"] = os.pathsep.join(path_prefixes) + os.pathsep + env.get("PATH", "")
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


def _command_timeout_sec() -> float:
    raw = (os.environ.get(_PYTEST_TIMEOUT_ENV) or "").strip()
    try:
        return float(raw) if raw else _PYTEST_TIMEOUT_DEFAULT_SEC
    except ValueError:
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


def _finalize_report(root: Path, rel: str) -> None:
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
    except Exception:
        pass
    return remote


def _run_on_baseline(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
    worker: Callable[[Path], T | None],
) -> T | None:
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
            return None
        wt = Path(tmp)
        _prepare_report(wt, report_path)
        try:
            rc, _ = run_command(wt, command, python_root=root)
        except CommandStartError:
            return None
        if rc in _INTERRUPTED_RC:
            return None
        return worker(wt)
    except Exception:
        return None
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
) -> set[str] | None:
    """Return func-level IDs failing on the baseline ref, or None when unavailable."""

    def worker(wt: Path) -> set[str] | None:
        report = wt / report_path
        ids = read_junit_failed_ids(report)
        if ids is None:
            return None
        return {_func_id(i) for i in ids}

    return _run_on_baseline(root, base_branch, command, report_path, worker)


@dataclass(frozen=True)
class SarifViolation:
    rule_id: str
    rel_path: str
    start_line: int
    message: str
    auto_fixable: bool


def _sarif_uri_to_rel(uri: str, root: Path) -> str:
    raw = uri.strip()
    if raw.startswith("file://"):
        path = Path(unquote(raw[7:]))
    else:
        path = Path(unquote(raw))
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return raw


def read_sarif_violations(path: Path, root: Path) -> list[SarifViolation] | None:
    """Parse SARIF at ``path``; return violations with paths relative to ``root``."""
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
    out: list[SarifViolation] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        results = run.get("results")
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("ruleId") or "").strip()
            if not rule_id:
                continue
            locs = item.get("locations")
            if not isinstance(locs, list) or not locs:
                continue
            loc0 = locs[0]
            if not isinstance(loc0, dict):
                continue
            phys = loc0.get("physicalLocation")
            if not isinstance(phys, dict):
                continue
            art = phys.get("artifactLocation")
            if not isinstance(art, dict):
                continue
            uri = str(art.get("uri") or "").strip()
            if not uri:
                continue
            rel = _sarif_uri_to_rel(uri, root)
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
            fixes = item.get("fixes")
            auto = bool(
                isinstance(fixes, list)
                and fixes
                and rule_id not in _LINT_NO_AUTOFIX_RULES
            )
            out.append(
                SarifViolation(rule_id, rel, start_line, message, auto),
            )
    return out


def _sarif_violation_key(violation: SarifViolation, root: Path) -> tuple[str, str]:
    """Stable key: rule id plus stripped source line (not row number)."""
    line = ""
    try:
        lines = (root / violation.rel_path).read_text(encoding="utf-8").splitlines()
        if 1 <= violation.start_line <= len(lines):
            line = lines[violation.start_line - 1].strip()
    except OSError:
        pass
    return violation.rule_id, line


def _baseline_sarif_keys(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
) -> Counter[tuple[str, str]] | None:

    def worker(wt: Path) -> Counter[tuple[str, str]] | None:
        report = wt / report_path
        violations = read_sarif_violations(report, wt)
        if violations is None:
            return None
        return Counter(_sarif_violation_key(v, wt) for v in violations)

    return _run_on_baseline(root, base_branch, command, report_path, worker)


def _lint_sarif_minus_baseline(
    root: Path,
    base_branch: str,
    command: Sequence[str],
    report_path: str,
    violations: list[SarifViolation],
) -> tuple[list[SarifViolation], list[SarifViolation], bool]:
    baseline = _baseline_sarif_keys(root, base_branch, command, report_path)
    baseline_unavailable = baseline is None
    if baseline_unavailable or not baseline:
        return violations, [], baseline_unavailable
    counts = Counter(baseline)
    new: list[SarifViolation] = []
    preexisting: list[SarifViolation] = []
    for v in sorted(
        violations,
        key=lambda item: (item.rel_path, item.start_line, item.rule_id),
    ):
        key = _sarif_violation_key(v, root)
        if counts[key] > 0:
            counts[key] -= 1
            preexisting.append(v)
        else:
            new.append(v)
    return new, preexisting, baseline_unavailable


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
        rc, output = run_command(self._root, self._command)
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
            rc, output = run_command(self._root, self._command)
            return self._judge_sarif(rc, output)
        finally:
            _finalize_report(self._root, self._report_path)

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
        violations = read_sarif_violations(report, self._root)
        if violations is None or not violations:
            auto_fixable = bool(self._fix_command)
            return [Violation(
                rule_id="lint.command_failure",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=auto_fixable,
                fix_hint="Re-run lint fix command" if auto_fixable else None,
            )]
        new_v, preexisting, baseline_unavailable = _lint_sarif_minus_baseline(
            self._root,
            self._base,
            self._command,
            self._report_path,
            violations,
        )
        if not new_v:
            return []

        fix_hint = "Re-run lint fix command" if self._fix_command else None
        if preexisting:
            pre = ", ".join(
                f"{v.rule_id}@{v.rel_path}:{v.start_line}" for v in preexisting
            )
            tail = f"; preexisting on origin/{self._base} (non-blocking): {pre}"
            fix_hint = (fix_hint or "Fix lint before proceeding") + tail

        out: list[Violation] = []
        for v in new_v:
            message = f"{v.rel_path}:{v.start_line}: {v.message or v.rule_id}"
            if baseline_unavailable:
                message += " baseline unavailable"
            auto = bool(self._fix_command and v.auto_fixable)
            out.append(Violation(
                rule_id=f"lint.{v.rule_id}",
                severity="fail",
                message=message,
                location=v.rel_path,
                auto_fixable=auto,
                fix_hint=fix_hint if auto else None,
            ))
        return out

    def fix(self, inp: ContractInput) -> ContractInput:
        if self._fix_command:
            run_command(self._root, self._fix_command)
        return inp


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

    def _derive(self, new_ids: list[str]) -> list[str]:
        from issuesmith.config import get_config
        from issuesmith.gates import worktree as _wt

        derived_allow = get_config().derived_allow
        if not new_ids or not derived_allow.enabled:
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
            for path in proc.stdout.splitlines():
                path = path.strip()
                if not path or not path.startswith(prefix):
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

    def _run_cmd(self) -> tuple[int, str]:
        if self._report == "junit" and self._report_path:
            _prepare_report(self._root, self._report_path)
        return run_command(self._root, self._command)

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        self.derived_allow_paths = []
        rc, output = self._run_cmd()
        try:
            if self._report == "junit" and self._report_path:
                return self._judge_junit(rc, output)
            return self._judge_exit_code(rc, output)
        finally:
            if self._report == "junit" and self._report_path:
                _finalize_report(self._root, self._report_path)

    def _judge_exit_code(self, rc: int, output: str) -> list[Violation]:
        if rc == 0:
            return []
        if rc in _INTERRUPTED_RC:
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
        if rc in _INTERRUPTED_RC:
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
            return [Violation(
                rule_id="tests.command_failure",
                severity="fail",
                message=_tail(output),
                location=None,
                auto_fixable=False,
                fix_hint="Fix failing tests before proceeding",
            )]

        baseline_failed = _baseline_junit_failed(
            self._root, self._base, self._command, self._report_path
        )
        baseline_unavailable = baseline_failed is None

        new_ids: list[str] = []
        preexisting_ids: list[str] = []
        for test_id in ids:
            if not baseline_unavailable and _func_id(test_id) in baseline_failed:
                preexisting_ids.append(test_id)
            else:
                new_ids.append(test_id)

        if not new_ids:
            return []

        self.derived_allow_paths = self._derive(new_ids)

        fix_hint = "Fix failing tests before proceeding"
        if preexisting_ids:
            fix_hint += (
                f"; preexisting on origin/{self._base} (non-blocking):"
                f" {', '.join(preexisting_ids)}"
            )

        violations: list[Violation] = []
        for test_id in new_ids:
            message = test_id
            if baseline_unavailable:
                message += " baseline unavailable"
            violations.append(Violation(
                rule_id="tests.junit_failure",
                severity="fail",
                message=message,
                location=test_id,
                auto_fixable=False,
                fix_hint=fix_hint,
            ))
        return violations

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp
