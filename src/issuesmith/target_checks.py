"""Load target-repo lint/test commands from ``.issuesmith/checks.yaml`` (#8228)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml
from ghdag.io import file_lock

from issuesmith.errors import IssuesmithError, read_user_text
from issuesmith.gate_registry import Violation
from issuesmith.gates.base import ContractInput
from issuesmith.gates.command import CommandStartError

CHECKS_RELPATH = Path(".issuesmith/checks.yaml")

_OUTPUT_TAIL = 2000
_PYTEST_TIMEOUT_DEFAULT_SEC = 1500.0

_TOP_KEYS = frozenset({"lint", "test", "setup", "version"})
_LINT_KEYS = frozenset({"command", "fix_command", "report", "report_path"})
_TEST_KEYS = frozenset({"command", "report", "report_path"})
_REPORT_JUNIT = frozenset({"junit"})
_REPORT_SARIF = frozenset({"sarif"})
_SETUP_KEYS = frozenset({"command", "inputs", "key_command", "path"})
_SETUP_KEY_COMMAND_TIMEOUT_SEC = 30.0
_STDERR_LOG_TAG = "issuesmith"
_VERSION_KEYS = frozenset({"policy", "bump_command"})
_VERSION_POLICIES: dict[str, Literal["none", "pyproject", "command"]] = {
    "none": "none",
    "pyproject": "pyproject",
    "command": "command",
}


class TargetChecksError(IssuesmithError, ValueError):
    """Invalid ``.issuesmith/checks.yaml`` contents."""

    code = "CONFIG_ERROR"

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            hint=hint or "fix .issuesmith/checks.yaml per the milestone design",
        )


@dataclass(frozen=True)
class LintChecks:
    command: tuple[str, ...]
    fix_command: tuple[str, ...]
    report: str = ""
    report_path: str = ""


@dataclass(frozen=True)
class TestChecks:
    command: tuple[str, ...]
    report: str
    report_path: str


@dataclass(frozen=True)
class SetupChecks:
    command: tuple[str, ...]
    inputs: tuple[str, ...]
    path: tuple[str, ...]
    key_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class VersionChecks:
    policy: Literal["none", "pyproject", "command"]
    bump_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class TargetChecks:
    lint: LintChecks
    test: TestChecks
    setup: SetupChecks = SetupChecks((), (), ())
    version: VersionChecks | None = None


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


def _parse_report_fields(
    raw: Mapping[str, Any],
    *,
    section: str,
    allowed_reports: frozenset[str],
) -> tuple[str, str]:
    report = ""
    if "report" in raw:
        rep = raw["report"]
        if not isinstance(rep, str):
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: {section}.report must be a string",
                hint=f'{section}.report must be "" or one of: '
                f"{', '.join(sorted(allowed_reports))}",
            )
        report = rep.strip()
        if report and report not in allowed_reports:
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: {section}.report must be "
                f"{sorted(allowed_reports)!r} when set",
                hint=f'use report: {next(iter(allowed_reports))} or omit report',
            )
    report_path = ""
    if "report_path" in raw:
        rp = raw["report_path"]
        if not isinstance(rp, str) or not rp.strip():
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: {section}.report_path "
                "must be a non-empty string",
                hint="set report_path to a relative path when report is set",
            )
        report_path = rp.strip()
        if Path(report_path).is_absolute() or ".." in Path(report_path).parts:
            raise TargetChecksError(
                f"{CHECKS_RELPATH.as_posix()}: {section}.report_path "
                "must be a relative path",
                hint="use a path relative to the worktree root without '..'",
            )
    if bool(report) != bool(report_path):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: {section}.report and "
            f"{section}.report_path must be set together",
            hint=f'set both report and report_path under {section}',
        )
    return report, report_path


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
    report, report_path = _parse_report_fields(
        raw, section="lint", allowed_reports=_REPORT_SARIF,
    )
    return LintChecks(
        command=command,
        fix_command=fix_command,
        report=report,
        report_path=report_path,
    )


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
    report, report_path = _parse_report_fields(
        raw, section="test", allowed_reports=_REPORT_JUNIT,
    )
    return TestChecks(command=command, report=report, report_path=report_path)


def _parse_relative_path(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: {field} must be a non-empty string",
            hint="use a relative path under the worktree",
        )
    rel = raw.strip()
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: {field} must be a relative path",
            hint="use a path relative to the worktree root without '..'",
        )
    return rel


def _parse_relative_path_list(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    paths = _string_list(raw, field=field)
    return tuple(_parse_relative_path(p, field=f"{field}[{i}]") for i, p in enumerate(paths))


def _parse_version(raw: Any) -> VersionChecks | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: version must be a mapping",
            hint="version: {policy: none}",
        )
    _reject_unknown_keys(raw, _VERSION_KEYS, "version")
    if "policy" not in raw:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: version.policy is required",
            hint="version: {policy: none | pyproject | command}",
        )
    policy_raw = raw["policy"]
    if not isinstance(policy_raw, str):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: version.policy must be a string",
            hint="version: {policy: none | pyproject | command}",
        )
    policy = _VERSION_POLICIES.get(policy_raw.strip())
    if policy is None:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: version.policy must be one of "
            f"{sorted(_VERSION_POLICIES)}, got {policy_raw!r}",
            hint="version: {policy: none | pyproject | command}",
        )
    bump_command = _string_list(raw.get("bump_command"), field="version.bump_command")
    if policy == "command" and not bump_command:
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: version.bump_command is required "
            "when version.policy is 'command'",
            hint='version: {policy: command, bump_command: [sh, -c, "true"]}',
        )
    return VersionChecks(policy=policy, bump_command=bump_command)


def _parse_setup(raw: Any) -> SetupChecks:
    if raw is None:
        return SetupChecks((), (), ())
    if not isinstance(raw, Mapping):
        raise TargetChecksError(
            f"{CHECKS_RELPATH.as_posix()}: setup must be a mapping",
            hint="setup: {command: [...], inputs: [...], path: [...]}",
        )
    _reject_unknown_keys(raw, _SETUP_KEYS, "setup")
    command = _string_list(raw.get("command"), field="setup.command")
    inputs = _parse_relative_path_list(raw.get("inputs"), field="setup.inputs")
    path = _parse_relative_path_list(raw.get("path"), field="setup.path")
    key_command = _string_list(raw.get("key_command"), field="setup.key_command")
    return SetupChecks(
        command=command,
        inputs=inputs,
        path=path,
        key_command=key_command,
    )


class TargetSetupError(CommandStartError):
    """Declared setup command failed or its stamp file could not be resolved."""

    code = "FAILED"


class _KeyCommandError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _setup_marker_path(worktree: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "--git-path", "issuesmith-setup.json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise TargetSetupError(
            "could not resolve setup stamp path via git",
            hint="ensure the worktree is a git checkout",
        )
    rel = proc.stdout.strip()
    if not rel:
        raise TargetSetupError("git returned an empty setup stamp path")
    marker = Path(rel)
    if not marker.is_absolute():
        marker = worktree / marker
    return marker


def _setup_cache_key(worktree: Path, inputs: tuple[str, ...]) -> str:
    checks_path = worktree / CHECKS_RELPATH
    digest = hashlib.sha256()
    digest.update(checks_path.read_bytes())
    for rel in inputs:
        digest.update(rel.encode())
        digest.update(b"\0")
        inp = worktree / rel
        if inp.is_file():
            digest.update(inp.read_bytes())
        else:
            digest.update(b"missing")
    return digest.hexdigest()


def _resolve_setup_paths(worktree: Path, path: tuple[str, ...]) -> tuple[Path, ...]:
    root = worktree.resolve()
    return tuple((root / rel).resolve() for rel in path)


def child_env(
    base: Mapping[str, str],
    path_prefixes: Sequence[Path],
) -> dict[str, str]:
    """Return the environment dict for child processes in a target worktree."""
    env = dict(base)
    if path_prefixes:
        prefix = os.pathsep.join(str(d) for d in path_prefixes)
        prior = env.get("PATH", "")
        env["PATH"] = prefix + ((os.pathsep + prior) if prior else "")
    venv = env.get("VIRTUAL_ENV")
    if venv:
        try:
            if os.path.realpath(venv) == os.path.realpath(sys.prefix):
                del env["VIRTUAL_ENV"]
        except OSError:
            pass
    return env


def _read_setup_stamp(
    marker: Path,
    key: str,
    output_digest: str | None = None,
) -> bool:
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, Mapping):
        return False
    if data.get("key") != key:
        return False
    if output_digest is None:
        return True
    return data.get("key_output") == output_digest


def _write_setup_stamp(
    marker: Path,
    key: str,
    output_digest: str | None = None,
) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, str] = {"key": key}
    if output_digest is not None:
        payload["key_output"] = output_digest
    marker.write_text(json.dumps(payload), encoding="utf-8")


def _key_command_digest(worktree: Path, command: tuple[str, ...]) -> str:
    limit = _SETUP_KEY_COMMAND_TIMEOUT_SEC
    try:
        proc = subprocess.run(
            list(command),
            capture_output=True,
            check=False,
            cwd=str(worktree),
            env=child_env(os.environ, ()),
            stdin=subprocess.DEVNULL,
            timeout=limit,
        )
    except subprocess.TimeoutExpired as exc:
        raise _KeyCommandError(f"timed out after {limit:g} s") from exc
    except OSError as exc:
        raise _KeyCommandError(f"could not be started: {exc}") from exc
    if proc.returncode != 0:
        raise _KeyCommandError(f"exit code {proc.returncode}")
    return hashlib.sha256(proc.stdout or b"").hexdigest()


def _setup_command_timeout_sec() -> float:
    return _PYTEST_TIMEOUT_DEFAULT_SEC


_SETUP_ATTEMPTS = 2
_SETUP_RETRY_WAIT_SEC = 5.0


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


def _combined_tail(proc: subprocess.CompletedProcess[str]) -> str:
    return ((proc.stdout or "") + (proc.stderr or ""))[-_OUTPUT_TAIL:]


def _run_setup_command(worktree: Path, command: tuple[str, ...]) -> None:
    limit = _setup_command_timeout_sec()
    for attempt in range(1, _SETUP_ATTEMPTS + 1):
        try:
            proc = subprocess.run(
                list(command),
                capture_output=True,
                text=True,
                check=False,
                cwd=str(worktree),
                env=child_env(os.environ, ()),
                timeout=limit,
            )
        except subprocess.TimeoutExpired as exc:
            partial = (exc.stdout or "") if isinstance(exc.stdout, str) else (
                (exc.stdout or b"").decode(errors="replace")
            )
            err = (exc.stderr or "") if isinstance(exc.stderr, str) else (
                (exc.stderr or b"").decode(errors="replace")
            )
            tail = (partial + err)[-_OUTPUT_TAIL:]
            raise TargetSetupError(
                f"setup command {list(command)!r} timed out after {limit:.0f} s: {tail}"
            ) from exc
        except OSError as exc:
            raise TargetSetupError(
                f"setup command could not be started: {command!r}: {exc}",
            ) from exc
        if proc.returncode == 0:
            return
        if attempt < _SETUP_ATTEMPTS:
            print(
                f"{_STDERR_LOG_TAG}: setup command failed with exit code "
                f"{proc.returncode}; retrying (attempt {attempt + 1} of "
                f"{_SETUP_ATTEMPTS})",
                file=sys.stderr,
            )
            first_tail = _combined_tail(proc)
            if first_tail.strip():
                print(first_tail.rstrip("\n"), file=sys.stderr)
            _sleep(_SETUP_RETRY_WAIT_SEC)
            continue
        tail = _combined_tail(proc)
        raise TargetSetupError(
            f"setup command {list(command)!r} failed with exit code "
            f"{proc.returncode} after {_SETUP_ATTEMPTS} attempts: {tail}"
        )


def ensure_setup(worktree: Path) -> tuple[Path, ...]:
    """Run declared setup when needed; return absolute PATH prefix directories."""
    declared = load_target_checks(worktree)
    if declared is None:
        return ()
    setup = declared.setup
    paths = _resolve_setup_paths(worktree, setup.path)
    if not setup.command:
        return paths
    key = _setup_cache_key(worktree, setup.inputs)
    marker = _setup_marker_path(worktree)
    output_digest: str | None = None
    key_command_failed: str | None = None
    if setup.key_command:
        try:
            output_digest = _key_command_digest(worktree, setup.key_command)
        except _KeyCommandError as exc:
            key_command_failed = exc.reason

    if _read_setup_stamp(marker, key, output_digest):
        if key_command_failed is not None:
            print(
                f"{_STDERR_LOG_TAG}: setup key_command failed ({key_command_failed}); "
                "reusing existing setup",
                file=sys.stderr,
            )
        return paths
    if key_command_failed is not None:
        print(
            f"{_STDERR_LOG_TAG}: setup key_command failed ({key_command_failed}); "
            "running setup without its output",
            file=sys.stderr,
        )
    with file_lock(marker.with_suffix(".lock")):
        if not _read_setup_stamp(marker, key, output_digest):
            _run_setup_command(worktree, setup.command)
            _write_setup_stamp(marker, key, output_digest)
    return paths


def parse_target_checks(text: str) -> TargetChecks:
    """Parse declaration YAML text into :class:`TargetChecks`."""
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
        setup=_parse_setup(data.get("setup")),
        version=_parse_version(data.get("version")),
    )


def load_target_checks(worktree: Path) -> TargetChecks | None:
    """Return declared checks, or ``None`` when the declaration file is absent."""
    path = _checks_file(worktree)
    if not path.is_file():
        return None
    text = read_user_text(
        path, what=CHECKS_RELPATH.as_posix(), error=TargetChecksError
    )
    return parse_target_checks(text)


class SkippedGate:
    """Lint/tests gate that skips when the target declares an empty command."""

    def __init__(self, gate_id: str, reason: str = "target_declares_none") -> None:
        self._gate_id = gate_id
        self._reason = reason

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        print(
            f"[{self._gate_id}] skipped (reason={self._reason})",
            file=sys.stderr,
        )
        return []

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp


__all__ = [
    "CHECKS_RELPATH",
    "LintChecks",
    "SetupChecks",
    "SkippedGate",
    "TargetChecks",
    "TargetChecksError",
    "TargetSetupError",
    "TestChecks",
    "VersionChecks",
    "child_env",
    "ensure_setup",
    "load_target_checks",
    "parse_target_checks",
]
