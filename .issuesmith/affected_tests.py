#!/usr/bin/env python3
"""Run pytest only on tests that mirror changed files (P1 / CP2 affected scope)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

TIMEOUT_SECONDS = 300
_CONVENTIONS_DIR = "tests/conventions"
_FAILED_CASES_ENV = "ISSUESMITH_FAILED_JUNIT_CASES"
_ALLOWED_CASE_KEYS = frozenset({"id", "file"})

_EMPTY_JUNIT = (
    '<testsuites><testsuite name="affected" tests="0" failures="0" '
    'errors="0" skipped="0"/></testsuites>'
)


def _run_git(repo: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def changed_files(root: Path) -> list[str]:
    """Paths changed vs origin/main plus untracked files (sorted POSIX paths)."""
    try:
        base = _run_git(root, ["merge-base", "origin/main", "HEAD"]).strip()
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("cannot resolve merge-base") from exc
    diff_out = _run_git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "--diff-filter=d",
            base,
        ],
    )
    diff_names = [p for p in diff_out.splitlines() if p]
    untracked_out = _run_git(
        root,
        ["ls-files", "--others", "--exclude-standard"],
    )
    untracked = [p for p in untracked_out.splitlines() if p]
    return sorted(set(diff_names) | set(untracked))


def _module_name(posix_path: str) -> str | None:
    path = PurePosixPath(posix_path)
    if path.name == "__init__.py":
        if len(path.parts) < 3:
            return None
        return path.parent.name
    if path.suffix != ".py":
        return None
    return path.stem


def _is_under_fixtures(posix: str) -> bool:
    return posix == "tests/fixtures" or posix.startswith("tests/fixtures/")


def _collect_tests_under(directory: Path, repo: Path) -> list[str]:
    if not directory.is_dir():
        return []
    selected: list[str] = []
    for path in sorted(directory.rglob("test_*.py")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo).as_posix()
        if _is_under_fixtures(rel):
            continue
        selected.append(rel)
    return selected


def _tests_for_module(repo: Path, mod: str) -> list[str]:
    tests_root = repo / "tests"
    if not tests_root.is_dir():
        return []
    found: set[str] = set()
    exact_name = f"test_{mod}.py"
    prefix = f"test_{mod}_"
    for path in tests_root.rglob("test_*.py"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo).as_posix()
        if _is_under_fixtures(rel):
            continue
        name = path.name
        if name == exact_name or name.startswith(prefix):
            found.add(rel)
    return sorted(found)


def _normalize_repo_file(root: Path, raw: str) -> str | None:
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in text.split("/"):
        return None
    try:
        return (root / text).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _pytest_node_id(test_id: str, file_path: str) -> str:
    """Convert the gate's JUnit ``classname::name`` ID to a pytest node ID."""
    if test_id.startswith(f"{file_path}::"):
        return test_id
    if "::" not in test_id:
        raise ValueError("id is not a JUnit classname::name")

    classname, name = test_id.split("::", 1)
    path = PurePosixPath(file_path)
    module_parts = list(path.with_suffix("").parts)
    module_candidates = [".".join(module_parts)]
    if module_parts:
        module_candidates.append(module_parts[-1])

    class_parts: list[str] | None = None
    for module in sorted(set(module_candidates), key=len, reverse=True):
        if classname == module:
            class_parts = []
            break
        prefix = f"{module}."
        if classname.startswith(prefix):
            class_parts = classname[len(prefix):].split(".")
            break
    if class_parts is None:
        raise ValueError("id classname does not match file")

    return "::".join([file_path, *class_parts, name])


def parse_failed_junit_cases(root: Path, raw: str) -> list[str]:
    """Parse diagnostic JSON into pytest node IDs (fail closed on bad input)."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(data, list) or not data:
        raise ValueError("expected non-empty JSON array")
    node_ids: list[str] = []
    for row in data:
        if not isinstance(row, dict):
            raise ValueError("case must be an object")
        unknown = set(row) - _ALLOWED_CASE_KEYS
        if unknown:
            raise ValueError(f"unknown fields: {sorted(unknown)}")
        test_id = str(row.get("id") or "").strip()
        file_path = str(row.get("file") or "").strip()
        if not test_id or not file_path:
            raise ValueError("id and file are required")
        norm = _normalize_repo_file(root, file_path)
        if norm is None:
            raise ValueError("file outside worktree")
        node_ids.append(_pytest_node_id(test_id, norm))
    return sorted(set(node_ids))


def select_tests(root: Path, changed: Iterable[str]) -> list[str]:
    """Pick existing test_*.py paths for changed files (no git calls)."""
    selected: set[str] = set()
    include_conventions = False
    for raw in changed:
        posix = raw.replace("\\", "/")
        if posix.startswith("src/") or (
            posix.startswith("tests/") and not _is_under_fixtures(posix)
        ):
            include_conventions = True
        if _is_under_fixtures(posix):
            continue

        if posix.startswith("tests/"):
            path = PurePosixPath(posix)
            name = path.name
            if name.startswith("test_") and name.endswith(".py"):
                candidate = root / posix
                if candidate.is_file():
                    selected.add(posix)
                continue
            if name == "conftest.py":
                selected.update(_collect_tests_under(root / path.parent, root))
            continue

        if posix.startswith("src/"):
            mod = _module_name(posix)
            if mod is not None:
                selected.update(_tests_for_module(root, mod))

    if include_conventions:
        selected.update(_collect_tests_under(root / _CONVENTIONS_DIR, root))

    return sorted(selected)


def write_empty_junit(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_EMPTY_JUNIT, encoding="utf-8")


def _junit_path_from_argv(argv: list[str]) -> Path | None:
    for arg in argv:
        if arg.startswith("--junitxml="):
            return Path(arg.split("=", 1)[1])
    return None


def pytest_script() -> str | None:
    """Return the pytest console script next to the running interpreter."""
    return shutil.which("pytest", path=str(Path(sys.executable).parent))


def run_pytest(args: list[str]) -> int:
    script = pytest_script()
    if script is None:
        print(
            f"affected tests: pytest console script not found next to {sys.executable}",
            file=sys.stderr,
        )
        return 2
    cmd = [script, "--assert=plain", *args]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run(cmd, timeout=TIMEOUT_SECONDS, env=env)
        return proc.returncode
    except subprocess.TimeoutExpired:
        print("affected tests exceeded 300s", file=sys.stderr)
        return 124


def main(argv: list[str]) -> int:
    root = Path.cwd()
    diagnostic_raw = (os.environ.get(_FAILED_CASES_ENV) or "").strip()
    if diagnostic_raw:
        try:
            selected = parse_failed_junit_cases(root, diagnostic_raw)
        except ValueError as exc:
            print(
                f"affected tests: invalid {_FAILED_CASES_ENV}: {exc}",
                file=sys.stderr,
            )
            return 2
    else:
        try:
            changed = changed_files(root)
        except RuntimeError:
            print(
                "affected tests: cannot resolve merge-base with origin/main",
                file=sys.stderr,
            )
            return 2
        selected = select_tests(root, changed)
        # Collect the whole suite as CI does, so errors in unselected files show.
        collect_rc = run_pytest(["--collect-only", *argv])
        if collect_rc not in (0, 5):
            return collect_rc
    if not selected:
        junit = _junit_path_from_argv(argv)
        if junit is not None:
            write_empty_junit(junit)
        return 0

    return run_pytest([*argv, *selected])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
