"""Worktree gates: lint, tests, external_leak, base_freshness (#3626), importer_import (#5013), publish_diff (#7031).

Each gate checks the worktree filesystem state and, where possible, applies a
deterministic fix (narrowing-only: ruff --fix, git ff). fix() never widens
allow_paths or adds new scope.
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Literal, Sequence

from issuesmith.bump_commits import BumpCommitsError, bump_versions_in_range, strip_bump_version_lines
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.design_lint_rules import (
    check_test_version_exact_assert,
    check_version_line_in_diff,
)
from issuesmith.gates.base import ContractInput
from issuesmith.worktree import fetch_base_gate_result

_CHANGED_FILES_EXCLUDE_PREFIXES: tuple[str, ...] = ("jobs/", "logs/", ".pipeline-state/")

_LINT_NO_AUTOFIX_RULES: frozenset[str] = frozenset({"F401", "F811", "F841"})
_LINT_NO_AUTOFIX_HINT = (
    " (Not auto-fixed. For re-exports imported by other modules, add to __all__ "
    "or append # noqa: {code} at line end; remove only if truly unused.)"
)


def _lint_auto_fixable(e: dict) -> bool:
    code = e.get("code", "")
    if code in _LINT_NO_AUTOFIX_RULES:
        return False
    fix = e.get("fix")
    if not fix:
        return False
    return fix.get("applicability") == "safe"


def _lint_violation_message(e: dict) -> str:
    base = f"{e.get('filename', '')}:{e.get('row', '')}: {e.get('message', '')}"
    code = e.get("code", "")
    if code in _LINT_NO_AUTOFIX_RULES:
        return base + _LINT_NO_AUTOFIX_HINT.format(code=code)
    return base


def _lint_fix_hint(e: dict, auto_fixable: bool) -> str | None:
    if auto_fixable:
        return "ruff check --fix"
    code = e.get("code", "")
    if code in _LINT_NO_AUTOFIX_RULES:
        return _LINT_NO_AUTOFIX_HINT.format(code=code)
    return None


def _lint_error_key(e: dict, lines: list[str]) -> tuple[str, str]:
    """Stable ruff violation key: rule code plus stripped source line (not row number)."""
    code = str(e.get("code", ""))
    loc = e.get("location")
    row = int(loc.get("row", 0)) if isinstance(loc, dict) else 0
    if row < 1 or row > len(lines):
        return code, ""
    return code, lines[row - 1].strip()


def _lint_baseline_keys(root: Path, ref: str, rel_path: str) -> Counter[tuple[str, str]]:
    """Ruff violations on ``git show <ref>:<rel_path>`` using the worktree ruff config."""
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return Counter()
    content = proc.stdout
    lines = content.splitlines()
    ruff = subprocess.run(
        [
            "ruff", "check", "--output-format=json",
            "--stdin-filename", rel_path, "-",
        ],
        input=content, capture_output=True, text=True, check=False, cwd=str(root),
    )
    try:
        errors = json.loads(ruff.stdout or "[]")
    except Exception:
        return Counter()
    if not isinstance(errors, list):
        return Counter()
    keys: list[tuple[str, str]] = []
    for e in errors:
        if isinstance(e, dict):
            keys.append(_lint_error_key(e, lines))
    return Counter(keys)


def _error_rel_path(root: Path, filename: str) -> str:
    try:
        return Path(filename).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return filename


def _lint_errors_minus_baseline(
    root: Path,
    base_branch: str,
    errors: list[dict],
) -> list[dict]:
    """Drop ruff errors that already exist on the baseline ref for the same file content key."""
    if not errors:
        return []
    baseline_ref = _baseline_ref(root, base_branch)
    by_file: dict[str, list[dict]] = {}
    for e in errors:
        rel = _error_rel_path(root, str(e.get("filename", "")))
        by_file.setdefault(rel, []).append(e)

    remaining: list[dict] = []
    for rel, file_errors in by_file.items():
        baseline = _lint_baseline_keys(root, baseline_ref, rel)
        if not baseline:
            remaining.extend(file_errors)
            continue
        try:
            wt_lines = (root / rel).read_text(encoding="utf-8").splitlines()
        except OSError:
            wt_lines = []
        counts = Counter(baseline)
        for e in sorted(
            file_errors,
            key=lambda item: (
                (item.get("location") or {}).get("row", 0)
                if isinstance(item.get("location"), dict)
                else 0
            ),
        ):
            key = _lint_error_key(e, wt_lines)
            if counts[key] > 0:
                counts[key] -= 1
                continue
            remaining.append(e)
    return remaining


def changed_files(worktree_path: Path, base_branch: str) -> list[str]:
    """Return sorted changed files vs origin/<base_branch> plus uncommitted/untracked.

    Excludes files under jobs/, logs/, .pipeline-state/, and deleted files.
    """
    committed: set[str] = set()
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"origin/{base_branch}...HEAD"],
        capture_output=True, text=True, check=False,
        cwd=str(worktree_path),
    )
    if proc.returncode == 0:
        for f in proc.stdout.splitlines():
            f = f.strip()
            if f:
                committed.add(f)

    status_files: set[str] = set()
    proc2 = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True, check=False,
        cwd=str(worktree_path),
    )
    if proc2.returncode == 0:
        for line in proc2.stdout.splitlines():
            if len(line) < 4:
                continue
            fname = line[3:].strip()
            if not fname:
                continue
            if " -> " in fname:
                fname = fname.split(" -> ", 1)[1].strip()
            status_files.add(fname)

    all_files = committed | status_files
    return sorted(
        f for f in all_files
        if not any(f.startswith(p) for p in _CHANGED_FILES_EXCLUDE_PREFIXES)
        and (worktree_path / f).exists()
    )


def untracked_files(worktree_path: Path) -> set[str]:
    """Return relative paths of untracked files in the worktree (POSIX slashes).

    Uses ``git status --porcelain -z`` so paths are not shell-quoted. Returns an
    empty set when git exits non-zero. Paths ignored by ``.gitignore`` are omitted.
    """
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(worktree_path),
    )
    if proc.returncode != 0:
        return set()
    found: set[str] = set()
    for entry in proc.stdout.split("\0"):
        if len(entry) < 4 or not entry.startswith("??"):
            continue
        fname = entry[3:].strip()
        if fname:
            found.add(fname)
    return found


class LintGate:
    """Run ruff check on changed .py files in the worktree; fix via ruff --fix."""

    def __init__(
        self, worktree_path: Path, allow_paths: list[str], base_branch: str = "main"
    ) -> None:
        self._root = worktree_path
        self._paths = allow_paths
        self._base_branch = base_branch

    def _targets(self) -> list[str]:
        """Return .py files from changed_files (not allow_paths globs)."""
        try:
            files = changed_files(self._root, self._base_branch)
        except Exception:
            files = [p for p in self._paths if (self._root / p).exists()]
        return [str(self._root / f) for f in files if f.endswith(".py")]

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        targets = self._targets()
        if not targets:
            return []
        proc = subprocess.run(
            ["ruff", "check", "--output-format=json", *targets],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode == 0:
            return []
        try:
            errors = json.loads(proc.stdout or "[]")
        except Exception:
            errors = []
        if not errors:
            return [Violation(
                rule_id="lint.ruff_error",
                severity="fail",
                message=(proc.stderr or "ruff check failed").strip()[:400],
                location=None,
                auto_fixable=True,
                fix_hint="ruff check --fix",
            )]
        errors = _lint_errors_minus_baseline(self._root, self._base_branch, errors)
        if not errors:
            return []
        violations: list[Violation] = []
        for e in errors:
            auto_fixable = _lint_auto_fixable(e)
            violations.append(Violation(
                rule_id=f"lint.{e.get('code', 'unknown')}",
                severity="fail",
                message=_lint_violation_message(e),
                location=e.get("filename"),
                auto_fixable=auto_fixable,
                fix_hint=_lint_fix_hint(e, auto_fixable),
            ))
        return violations

    def fix(self, inp: ContractInput) -> ContractInput:
        targets = self._targets()
        if targets:
            subprocess.run(
                [
                    "ruff", "check", "--fix",
                    "--unfixable", ",".join(sorted(_LINT_NO_AUTOFIX_RULES)),
                    *targets,
                ],
                capture_output=True, check=False,
            )
        return inp


_PYTEST_TIMEOUT_ENV = "ISSUESMITH_PYTEST_TIMEOUT_SEC"
_PYTEST_TIMEOUT_DEFAULT_SEC = 1500.0


def count_commits_excluding_wip(worktree: Path, rev_range: str) -> int:
    """Count commits in ``rev_range``, excluding wip preservation commits."""
    proc = subprocess.run(
        [
            "git",
            "rev-list",
            "--count",
            "--invert-grep",
            "--grep=^Issuesmith-Wip: true$",
            rev_range,
        ],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return 0
    try:
        return int(proc.stdout.strip() or "0")
    except ValueError:
        return 0


def _pytest_timeout_sec() -> float:
    raw = (os.environ.get(_PYTEST_TIMEOUT_ENV) or "").strip()
    try:
        return float(raw) if raw else _PYTEST_TIMEOUT_DEFAULT_SEC
    except ValueError:
        return _PYTEST_TIMEOUT_DEFAULT_SEC


def _run_pytest_impl(
    root: Path,
    args: list[str],
    *,
    timeout: float | None = None,
    python_root: Path | None = None,
) -> tuple[int, str]:
    """Run pytest with `-q -rfE --tb=no` in `root`; prepend `root/src` to PYTHONPATH if present.

    A run that exceeds ``timeout`` (default ``ISSUESMITH_PYTEST_TIMEOUT_SEC`` or 1500 s)
    returns exit code 124 with a one-line message instead of hanging until the
    outer task timeout kills the whole step.
    """
    env = dict(os.environ)
    env.pop("ISSUESMITH_CONFIG", None)
    src = root / "src"
    if src.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (str(src) + ":" + existing) if existing else str(src)
    from issuesmith.config import get_config
    from issuesmith.worktree_python import WorktreePythonError, python_bin_for

    resolve_root = python_root if python_root is not None else root
    try:
        python_bin = python_bin_for(resolve_root)
    except WorktreePythonError as exc:
        cmd_hint = " ".join(get_config().tests.python_bin_command)
        return 127, f"{cmd_hint or 'python_bin_command'}: {exc}"
    if python_bin is not None:
        python_command = (str(python_bin / "python"),)
        prefix = str(python_bin)
        env["PATH"] = prefix + os.pathsep + env.get("PATH", "")
    else:
        python_command = get_config().tests.python_command
    cmd = [
        *python_command,
        "-m",
        "pytest",
        "-q",
        "-rfE",
        "--tb=no",
        "-p",
        "no:cacheprovider",
        *args,
    ]
    limit = timeout if timeout is not None else _pytest_timeout_sec()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True, text=True, check=False,
            cwd=str(root), env=env, timeout=limit,
        )
    except subprocess.TimeoutExpired as exc:
        partial = ((exc.stdout or b"") if isinstance(exc.stdout, bytes) else (exc.stdout or "").encode())
        tail = partial.decode(errors="replace")[-2000:]
        return 124, f"pytest timed out after {limit:.0f} s\n{tail}"
    except OSError as exc:
        return (
            127,
            f"tests.python_command could not be started: {' '.join(python_command)}: {exc}",
        )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _run_pytest(
    root: Path,
    args: list[str],
    *,
    timeout: float | None = None,
    python_root: Path | None = None,
) -> tuple[int, str]:
    return _run_pytest_impl(root, args, timeout=timeout, python_root=python_root)


def _run_pytest_rerun(
    root: Path,
    args: list[str],
    *,
    python_root: Path | None = None,
) -> tuple[int, str]:
    """Re-run a subset of tests for flaky detection (bypasses ``_run_pytest`` spies)."""
    return _run_pytest_impl(root, args, python_root=python_root)


def _parse_failed_ids(output: str) -> list[str]:
    """Extract unique test IDs from `FAILED`/`ERROR` lines; preserves spaces in parametrize IDs."""
    seen: set[str] = set()
    ids: list[str] = []
    for line in output.splitlines():
        if line.startswith("FAILED ") or line.startswith("ERROR "):
            rest = line.split(" ", 1)[1]
            test_id = rest.split(" - ")[0]
            if test_id not in seen:
                seen.add(test_id)
                ids.append(test_id)
    return ids


def _func_id(test_id: str) -> str:
    """Strip trailing `[...]` parameters; baseline comparison is function-level."""
    return re.sub(r"\[.*\]$", "", test_id)


def _baseline_ref(root: Path, base_branch: str) -> str:
    """Return merge-base of HEAD and origin/<base>, or origin/<base> when unavailable."""
    remote = f"origin/{base_branch}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "HEAD", remote],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if sha:
                return sha
    except Exception:
        pass
    return remote


def _baseline_failed_func_ids(
    root: Path, base_branch: str, ids: list[str]
) -> set[str] | None:
    """Return func-level IDs that also fail on the baseline ref, or None if unavailable."""
    tmp = tempfile.mkdtemp(dir=str(root.parent))
    baseline_ref = _baseline_ref(root, base_branch)
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", tmp, baseline_ref],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            return None

        # Only run IDs whose file exists in baseline; convert to function-level IDs.
        baseline_func_ids: list[str] = []
        seen: set[str] = set()
        for test_id in ids:
            file_path = test_id.split("::")[0]
            if (Path(tmp) / file_path).exists():
                fid = _func_id(test_id)
                if fid not in seen:
                    seen.add(fid)
                    baseline_func_ids.append(fid)

        if not baseline_func_ids:
            return set()

        rc, output = _run_pytest_impl(
            Path(tmp), baseline_func_ids, python_root=root
        )
        if rc >= 2:
            return None

        return {_func_id(i) for i in _parse_failed_ids(output)}
    except Exception:
        return None
    finally:
        subprocess.run(
            ["git", "-C", str(root), "worktree", "remove", "--force", tmp],
            capture_output=True, check=False,
        )
        subprocess.run(
            ["git", "-C", str(root), "worktree", "prune"],
            capture_output=True, check=False,
        )
        shutil.rmtree(tmp, ignore_errors=True)


_DERIVED_TESTS_PREFIX = "tests/"
_DIFF_DEF_RE = re.compile(r"^[+-]\s*(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")


def _exists_on_base(root: Path, base_branch: str, path: str) -> bool:
    proc = subprocess.run(
        ["git", "cat-file", "-e", f"origin/{base_branch}:{path}"],
        capture_output=True, check=False, cwd=str(root),
    )
    return proc.returncode == 0


def _src_module_name(path: str) -> str | None:
    """`src/a/b.py` → `a.b`; `src/a/__init__.py` → `a`; None outside src/*.py."""
    if not (path.startswith("src/") and path.endswith(".py")):
        return None
    parts = path[len("src/"):-len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or None


def _diff_public_names(root: Path, base_branch: str, path: str) -> set[str]:
    """Public def/class names on +/- lines of `git diff -U0 origin/<base> -- <path>`."""
    proc = subprocess.run(
        ["git", "diff", "-U0", f"origin/{base_branch}", "--", path],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return set()
    names: set[str] = set()
    for line in proc.stdout.splitlines():
        if line.startswith(("+++", "---")):
            continue
        m = _DIFF_DEF_RE.match(line)
        if m and not m.group(1).startswith("_"):
            names.add(m.group(1))
    return names


def _structural_change_paths(root: Path, base_branch: str, changed: list[str]) -> set[str]:
    """A / D paths and both sides of R* vs origin/<base> (worktree incl.), plus untracked adds.

    M and copies are excluded. Unparsable entries are skipped; git failure yields an empty set.
    """
    proc = subprocess.run(
        ["git", "diff", "--name-status", "--find-renames", "-z", f"origin/{base_branch}", "--"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return set()
    paths: set[str] = set()
    tokens = proc.stdout.split("\0")
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status[0] in "RC":
            if status[0] == "R" and i + 2 < len(tokens):
                paths.update(p for p in tokens[i + 1:i + 3] if p)
            i += 3
            continue
        if status in ("A", "D") and i + 1 < len(tokens) and tokens[i + 1]:
            paths.add(tokens[i + 1])
        i += 2
    # Untracked adds are absent from `git diff`.
    for path in changed:
        if path not in paths and (root / path).exists() and not _exists_on_base(
            root, base_branch, path
        ):
            paths.add(path)
    return paths


def _parent_dir_keys(paths: set[str]) -> set[str]:
    """Immediate POSIX parent dir of each path; root-level paths yield nothing."""
    keys: set[str] = set()
    for path in paths:
        parent = posixpath.dirname(posixpath.normpath(path))
        if parent and parent != ".":
            keys.add(parent)
    return keys


_HUNK_NEW_RE = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


def _hunk_enclosing_names(root: Path, base_branch: str, path: str) -> set[str]:
    """Public def/class names (outer ones too) enclosing new-side changed lines of `path`.

    Returns an empty set for non-.py / missing files, diff failure, bad hunks or SyntaxError.
    """
    from issuesmith.gate_rules import scope_coupling

    fp = root / path
    if not path.endswith(".py") or not fp.is_file():
        return set()
    proc = subprocess.run(
        ["git", "diff", "-U0", f"origin/{base_branch}", "--", path],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return set()
    ranges: list[tuple[int, int]] = []
    for line in proc.stdout.splitlines():
        if not line.startswith("@@"):
            continue
        m = _HUNK_NEW_RE.match(line)
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count > 0:
            ranges.append((start, start + count - 1))
    if not ranges:
        return set()
    try:
        tree = ast.parse(fp.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        end = node.end_lineno or node.lineno
        if node.name.startswith("_") or not scope_coupling._is_valid_key(node.name):
            continue
        if any(lo <= end and node.lineno <= hi for lo, hi in ranges):
            names.add(node.name)
    return names


_DIRECT_IMPORTER_LIMIT = 50


def _direct_src_importers(
    root: Path, base_branch: str, module: str, *, limit: int = _DIRECT_IMPORTER_LIMIT
) -> set[str]:
    """Return ``src/**/*.py`` paths on ``origin/<base_branch>`` that directly import ``module``."""
    mod = re.escape(module)
    pattern = rf"^[[:space:]]*(from {mod} import|import {mod}([[:space:]]|$|\.|,))"
    proc = subprocess.run(
        ["git", "grep", "-l", "-E", pattern, f"origin/{base_branch}", "--", "src/**/*.py"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return set()
    rev_prefix = f"origin/{base_branch}:"
    paths: set[str] = set()
    for line in proc.stdout.splitlines():
        p = line.strip()
        if not p:
            continue
        if p.startswith(rev_prefix):
            p = p[len(rev_prefix):]
        paths.add(p)
    if len(paths) > limit:
        return set()
    return paths


def _reference_keys(
    root: Path, base_branch: str, changed: list[str]
) -> tuple[set[str], set[str]]:
    """Return (substring keys, word keys) derived from the changed files (condition C)."""
    # Same key filter as scope_coupling (#3647). Module access: scope_coupling.py is outside
    # this change's scope, so the helper cannot be made public here.
    from issuesmith.gate_rules import scope_coupling

    _is_valid_key = scope_coupling._is_valid_key
    substr_keys: set[str] = set()
    word_keys: set[str] = set()
    for path in changed:
        substr_keys.add(path)
        module = _src_module_name(path)
        if module:
            substr_keys.add(module)
        stem = Path(path).stem
        if _is_valid_key(stem):
            word_keys.add(stem)
        if path.endswith(".py"):
            word_keys.update(
                n for n in _diff_public_names(root, base_branch, path) if _is_valid_key(n)
            )
            word_keys.update(_hunk_enclosing_names(root, base_branch, path))
    # Directory enumeration tests (glob over a dir) reference the parent dir only (#5134).
    substr_keys.update(_parent_dir_keys(_structural_change_paths(root, base_branch, changed)))
    seen_src_modules: set[str] = set()
    for path in changed:
        module = _src_module_name(path)
        if not module or module in seen_src_modules:
            continue
        seen_src_modules.add(module)
        for imp_path in _direct_src_importers(root, base_branch, module):
            substr_keys.add(imp_path)
            imp_module = _src_module_name(imp_path)
            if imp_module:
                substr_keys.add(imp_module)
            stem = Path(imp_path).stem
            if _is_valid_key(stem):
                word_keys.add(stem)
    return substr_keys, word_keys


def derive_static_test_allow_paths(
    root: Path,
    base_branch: str,
    candidates: list[str],
    changed: list[str],
    allow_paths: list[str],
) -> list[str]:
    """Return ``tests/**`` paths that may be derived without a pytest failure (#5884).

    Each candidate must be under ``tests/``, outside ``allow_paths``, exist on
    ``origin/<base_branch>``, and reference keys from ``changed`` (condition C).
    """
    if not candidates:
        return []

    substr_keys, word_keys = _reference_keys(root, base_branch, changed)
    word_res = [re.compile(rf"\b{re.escape(k)}\b") for k in sorted(word_keys)]

    derived: list[str] = []
    for path in sorted(set(candidates)):
        if not path.startswith(_DERIVED_TESTS_PREFIX):
            continue
        if any(fnmatch.fnmatch(path, pat) for pat in allow_paths):
            continue
        if not _exists_on_base(root, base_branch, path):
            continue
        try:
            text = (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(k in text for k in substr_keys) or any(r.search(text) for r in word_res):
            derived.append(path)
    return derived


def derive_test_allow_paths(
    root: Path,
    base_branch: str,
    failed_ids: list[str],
    changed: list[str],
    allow_paths: list[str],
) -> list[str]:
    """Return test files repair may edit beyond allow_paths (#3756).

    A file qualifies when (A) it is under ``tests/``, (B) it has a newly failing ID in
    ``failed_ids`` and exists on ``origin/<base_branch>``, and (C) its text references
    one of the keys derived from ``changed``. Files already matching allow_paths are
    excluded. Result is sorted and de-duplicated.
    """
    candidates: set[str] = set()
    for test_id in failed_ids:
        path = test_id.split("::")[0]
        if not path.startswith(_DERIVED_TESTS_PREFIX):
            continue
        if any(fnmatch.fnmatch(path, pat) for pat in allow_paths):
            continue
        candidates.add(path)
    if not candidates:
        return []
    return derive_static_test_allow_paths(
        root, base_branch, sorted(candidates), changed, allow_paths
    )


def derive_ledger_allow_paths(
    root: Path,
    base_branch: str,
    failed_ids: list[str],
    allow_paths: list[str],
    ledger_globs: Sequence[str],
) -> list[str]:
    """Return ratchet ledgers repair may shrink beyond allow_paths (#4791).

    A file qualifies when it sits directly in the directory of a newly failing test in
    ``failed_ids``, exists on ``origin/<base_branch>`` and matches one of
    ``ledger_globs``. Condition (C) of ``derive_test_allow_paths`` does not apply.
    Files already matching allow_paths are excluded. Result is sorted and de-duplicated.
    """
    if not ledger_globs:
        return []
    dirs = {
        str(Path(test_id.split("::")[0]).parent).replace(os.sep, "/")
        for test_id in failed_ids
    }
    derived: set[str] = set()
    for d in sorted(dirs):
        prefix = "" if d in ("", ".") else f"{d}/"
        proc = subprocess.run(
            ["git", "ls-tree", "--name-only", f"origin/{base_branch}", "--", prefix or "."],
            capture_output=True, text=True, check=False, cwd=str(root),
        )
        if proc.returncode != 0:
            continue
        for path in proc.stdout.splitlines():
            if not path.startswith(prefix) or "/" in path[len(prefix):]:
                continue
            if not any(fnmatch.fnmatch(path, pat) for pat in ledger_globs):
                continue
            if any(fnmatch.fnmatch(path, pat) for pat in allow_paths):
                continue
            derived.add(path)
    return sorted(derived)


def _path_from_pathlib_div(node: ast.AST) -> str | None:
    """Join string constants on the right spine of a ``Path / \"a\" / \"b\"`` chain."""
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)):
        return None
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.BinOp) and isinstance(current.op, ast.Div):
        right = current.right
        if isinstance(right, ast.Constant) and isinstance(right.value, str):
            parts.insert(0, right.value)
        else:
            break
        current = current.left
    if not parts:
        return None
    return "/".join(parts)


def _doc_path_candidates_in_tree(tree: ast.AST) -> set[str]:
    candidates: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            candidates.add(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            joined = _path_from_pathlib_div(node)
            if joined:
                candidates.add(joined)
    return candidates


def derive_doc_allow_paths(
    root: Path,
    base_branch: str,
    failed_ids: list[str],
    allow_paths: list[str],
) -> list[str]:
    """Return ``.md`` docs repair may edit when failing tests name them explicitly (#7125)."""
    derived: set[str] = set()
    parsed_files: set[str] = set()
    for test_id in failed_ids:
        path = test_id.split("::")[0]
        if not path.startswith(_DERIVED_TESTS_PREFIX):
            continue
        if path in parsed_files:
            continue
        parsed_files.add(path)
        if not _exists_on_base(root, base_branch, path):
            continue
        try:
            tree = ast.parse((root / path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            continue
        for cand in _doc_path_candidates_in_tree(tree):
            if not cand.endswith(".md"):
                continue
            if cand.startswith("/") or ".." in cand.split("/"):
                continue
            if not _exists_on_base(root, base_branch, cand):
                continue
            if any(fnmatch.fnmatch(cand, pat) for pat in allow_paths):
                continue
            derived.add(cand)
    return sorted(derived)


def derive_static_ledger_allow_paths(
    root: Path,
    base_branch: str,
    candidates: list[str],
    allow_paths: list[str],
    ledger_globs: Sequence[str],
) -> list[str]:
    """Return ratchet ledgers that may be derived without a pytest failure (#5884).

    Each candidate must match ``ledger_globs``, sit outside ``allow_paths``, and exist
    on ``origin/<base_branch>``.
    """
    if not ledger_globs or not candidates:
        return []
    derived: set[str] = set()
    for path in candidates:
        if not any(fnmatch.fnmatch(path, pat) for pat in ledger_globs):
            continue
        if any(fnmatch.fnmatch(path, pat) for pat in allow_paths):
            continue
        if not _exists_on_base(root, base_branch, path):
            continue
        derived.add(path)
    return sorted(derived)


def _mapped_test_paths(root: Path, changed: list[str]) -> list[str]:
    """Return existing test files that map to changed sources (tests/**/test_<stem>*.py).

    Changed files under tests/ are not mapped on their own: a failure there may sit next
    to preexisting failures, and only the full run reports those (non-blocking) and every
    new failure. They are still picked up when a changed source maps to them.
    """
    mapped: set[str] = set()
    for path in changed:
        p = Path(path)
        if p.suffix != ".py" or path.startswith("tests/"):
            continue
        for hit in root.glob(f"tests/**/test_{p.stem}*.py"):
            mapped.add(hit.relative_to(root).as_posix())
    return sorted(m for m in mapped if (root / m).is_file())


# rc of a pytest killed by SIGTERM/SIGKILL: negative from subprocess, 128+N via a shell.
_INTERRUPTED_RC: frozenset[int] = frozenset({143, 137, -15, -9})
_PYTEST_ENVIRONMENT_RC = 127
_PYTEST_TIMEOUT_RC = 124
_NO_TESTS_RC = 5
_SUMMARY_RE = re.compile(r"\bin \d+(?:\.\d+)?s\b")


def _log_run(mode: str, rc: int, elapsed: float) -> None:
    print(f"[tests] {mode}: rc={rc} elapsed={elapsed:.2f}s", file=sys.stderr)


def _log_durations(output: str) -> None:
    """Echo the `slowest` section and the final summary line of pytest output to stderr."""
    lines = output.splitlines()
    section: list[str] = []
    for i, line in enumerate(lines):
        if "slowest" in line and line.startswith("="):
            section.append(line)
            for rest in lines[i + 1:]:
                if rest.startswith("="):
                    break
                section.append(rest)
            break
    summary = next((ln for ln in reversed(lines) if _SUMMARY_RE.search(ln)), None)
    if summary is not None:
        section.append(summary)
    if section:
        print("\n".join(section), file=sys.stderr)


def _interrupted(rc: int) -> Violation:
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


_SKIP_NAMES: frozenset[str] = frozenset({"skip", "skipif", "xfail", "skipTest"})


def _test_shape(tree: ast.AST) -> tuple[list[str], int, int]:
    """Return (test function names, assert count, skip/xfail reference count)."""
    funcs: list[str] = []
    asserts = 0
    skips = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                funcs.append(node.name)
        elif isinstance(node, ast.Assert):
            asserts += 1
        elif isinstance(node, ast.Attribute) and node.attr in _SKIP_NAMES:
            skips += 1
        elif isinstance(node, ast.Name) and node.id in _SKIP_NAMES:
            skips += 1
    return funcs, asserts, skips


def _weakened(path: str, message: str) -> Violation:
    return Violation(
        rule_id="derived_allow.test_weakened",
        severity="fail",
        message=f"{path}: {message}",
        location=path,
        auto_fixable=False,
        fix_hint="Fix the expectation without removing tests or asserts",
    )


def _ledger_lines(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.strip()}


def _ledger_grew(path: str, message: str) -> Violation:
    return Violation(
        rule_id="derived_allow.ledger_grew",
        severity="fail",
        message=f"{path}: {message}",
        location=path,
        auto_fixable=False,
        fix_hint="Ledgers may only shrink: delete stale lines, never add",
    )


def _check_ledger_shrinks(root: Path, base_branch: str, path: str) -> Violation | None:
    """Fail when a derived ledger gains lines over ``origin/<base_branch>`` (#4791)."""
    proc = subprocess.run(
        ["git", "show", f"origin/{base_branch}:{path}"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return None
    try:
        head_text = (root / path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None  # Whole ledger removed; the tests gate catches any fallout.
    except (OSError, ValueError) as exc:
        return _ledger_grew(path, f"cannot read working tree file ({exc})")
    grown = sorted(_ledger_lines(head_text) - _ledger_lines(proc.stdout))
    if not grown:
        return None
    return _ledger_grew(path, f"ledger lines added: {', '.join(grown)}")


def check_derived_test_guard(
    root: Path,
    base_branch: str,
    paths: list[str],
    *,
    ledger_globs: Sequence[str] = (),
) -> list[Violation]:
    """Fail when a derived-allowed test file loses tests/asserts or gains skip/xfail.

    Paths matching ``ledger_globs`` are ratchet ledgers and may only lose lines (#4791).
    """
    violations: list[Violation] = []
    for path in paths:
        if path.endswith(".md"):
            continue
        if any(fnmatch.fnmatch(path, pat) for pat in ledger_globs):
            ledger_violation = _check_ledger_shrinks(root, base_branch, path)
            if ledger_violation is not None:
                violations.append(ledger_violation)
            continue
        proc = subprocess.run(
            ["git", "show", f"origin/{base_branch}:{path}"],
            capture_output=True, text=True, check=False, cwd=str(root),
        )
        try:
            head_text = (root / path).read_text(encoding="utf-8")
            head = _test_shape(ast.parse(head_text))
        except (OSError, SyntaxError, ValueError) as exc:
            violations.append(_weakened(path, f"cannot parse working tree file ({exc})"))
            continue
        if proc.returncode != 0:
            continue
        try:
            base = _test_shape(ast.parse(proc.stdout))
        except (SyntaxError, ValueError):
            continue
        base_funcs, base_asserts, base_skips = base
        head_funcs, head_asserts, head_skips = head
        if len(head_funcs) < len(base_funcs) or head_asserts < base_asserts:
            removed = sorted(set(base_funcs) - set(head_funcs))
            violations.append(_weakened(
                path,
                f"tests {len(base_funcs)}->{len(head_funcs)},"
                f" asserts {base_asserts}->{head_asserts};"
                f" removed: {', '.join(removed) or '(none)'}",
            ))
        if head_skips > base_skips:
            violations.append(Violation(
                rule_id="derived_allow.test_skipped",
                severity="fail",
                message=f"{path}: skip/xfail references {base_skips}->{head_skips}",
                location=path,
                auto_fixable=False,
                fix_hint="Do not skip or xfail tests to make them pass",
            ))
    return violations


class TestsGate:
    """Run pytest in the worktree with baseline comparison against `origin/<base_branch>`.

    - Runs tests mapped from changed files first (all mapped failures in one run); new failures there skip the full run.
    - Runs all tests (no -x) with `--durations` and collects all failure IDs.
    - rc from SIGTERM/SIGKILL → `tests.interrupted` (rerun only, no code change).
    - Failures that also fail on `origin/<base_branch>` are non-blocking (preexisting).
    - rc=2 (collection error) or rc=1 with no parseable IDs → fail-safe blocking violation.

    Assumes this gate runs outside a pytest session (dispatch process), not inside the host
    pytest harness, so tests/harness/pollution.py will not see worktree diffs from here.
    """

    def __init__(
        self,
        worktree_path: Path,
        test_paths: list[str] | None = None,
        base_branch: str = "main",
        allow_paths: list[str] | None = None,
    ) -> None:
        self._root = worktree_path
        self._test_paths = test_paths or ["tests"]
        self._base = base_branch
        self._allow_paths = list(allow_paths or [])
        # Side product of check() (#3756): tests allowed for repair beyond allow_paths.
        self.derived_allow_paths: list[str] = []

    def _derive(self, new_ids: list[str]) -> list[str]:
        """Compute derived allow_paths for newly failing tests (empty when disabled)."""
        from issuesmith.config import get_config

        derived_allow = get_config().derived_allow
        if not new_ids or not derived_allow.enabled:
            return []
        changed = changed_files(self._root, self._base)
        tests = derive_test_allow_paths(
            self._root, self._base, new_ids, changed, self._allow_paths
        )
        ledgers = derive_ledger_allow_paths(
            self._root, self._base, new_ids, self._allow_paths, derived_allow.ledger_globs
        )
        docs = derive_doc_allow_paths(
            self._root, self._base, new_ids, self._allow_paths
        )
        return sorted(set(tests) | set(ledgers) | set(docs))

    def _new_ids(self, ids: list[str]) -> list[str] | None:
        """Return IDs that do not fail on base, or None when the baseline is unavailable."""
        baseline_failed = _baseline_failed_func_ids(self._root, self._base, ids)
        if baseline_failed is None:
            return None
        return [i for i in ids if _func_id(i) not in baseline_failed]

    def _run(self, mode: str, args: list[str]) -> tuple[int, str]:
        started = time.monotonic()
        rc, output = _run_pytest(self._root, args)
        _log_run(mode, rc, time.monotonic() - started)
        return rc, output

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        self.derived_allow_paths = []
        try:
            changed = changed_files(self._root, self._base)
        except Exception:
            changed = []
        mapped = _mapped_test_paths(self._root, changed)
        if mapped:
            rc, output = self._run("mapped", mapped)
            # rc=5: nothing collected (helper-only file, all deselected); the full run decides.
            if rc not in (0, _NO_TESTS_RC):
                violations = self._judge(rc, output)
                if any(v.severity == "fail" for v in violations):
                    return violations

        targets = [str(self._root / p) for p in self._test_paths]
        rc, output = self._run("full", [*targets, "--durations=20", "--durations-min=1.0"])
        _log_durations(output)
        return self._judge(rc, output)

    def _judge(self, rc: int, output: str) -> list[Violation]:
        """Turn a pytest result into violations; [] when all failures are preexisting."""
        if rc == 0:
            return []

        if rc in _INTERRUPTED_RC:
            return [_interrupted(rc)]

        if rc == _PYTEST_ENVIRONMENT_RC:
            return [Violation(
                rule_id="tests.environment",
                severity="fail",
                message=output[-500:],
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        if rc == _PYTEST_TIMEOUT_RC:
            return [Violation(
                rule_id="tests.timeout",
                severity="fail",
                message=output[-500:],
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        if rc not in (0, 1):
            # Collection errors stay blocking, but newly broken files still get derived.
            collect_ids = _parse_failed_ids(output)
            if collect_ids:
                new_collect_ids = self._new_ids(collect_ids)
                if new_collect_ids:
                    self.derived_allow_paths = self._derive(new_collect_ids)
            return [Violation(
                rule_id="tests.collection_error",
                severity="fail",
                message=output[-500:],
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        ids = _parse_failed_ids(output)
        if not ids:
            return [Violation(
                rule_id="tests.collection_error",
                severity="fail",
                message=output[-500:],
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        baseline_failed = _baseline_failed_func_ids(self._root, self._base, ids)
        baseline_unavailable = baseline_failed is None

        new_ids: list[str] = []
        preexisting_ids: list[str] = []
        for test_id in ids:
            if not baseline_unavailable and _func_id(test_id) in baseline_failed:  # type: ignore[operator]
                preexisting_ids.append(test_id)
            else:
                new_ids.append(test_id)

        from issuesmith.config import get_config

        cfg = get_config()

        if not new_ids:
            return []

        reruns = cfg.tests.flaky_reruns
        flaky_ids: list[str] = []
        if reruns > 0 and new_ids:
            confirmed_failing = set(new_ids)
            for _ in range(reruns):
                if not confirmed_failing:
                    break
                rc2, out2 = _run_pytest_rerun(self._root, list(confirmed_failing))
                if rc2 == 0:
                    confirmed_failing = set()
                    break
                rerun_failed = set(_parse_failed_ids(out2))
                if rc2 != 1 or not rerun_failed:
                    # Timeout / collection error / unparsable output: inconclusive, keep blocking.
                    break
                confirmed_failing &= rerun_failed
            flaky_ids = [i for i in new_ids if i not in confirmed_failing]
            new_ids = [i for i in new_ids if i in confirmed_failing]

        if not new_ids and not flaky_ids:
            return []

        if not baseline_unavailable and new_ids:
            self.derived_allow_paths = self._derive(new_ids)
        derived = set(self.derived_allow_paths)

        fix_hint = "Fix failing tests before proceeding"
        if preexisting_ids:
            fix_hint += (
                f"; preexisting on origin/{self._base} (non-blocking):"
                f" {', '.join(preexisting_ids)}"
            )

        violations: list[Violation] = []
        for test_id in flaky_ids:
            violations.append(Violation(
                rule_id="tests.flaky",
                severity="warn",
                message=(
                    f"{test_id} (flaky: passed in at least one of {reruns} reruns)"
                ),
                location=test_id.split("::")[0] if "::" in test_id else None,
                auto_fixable=False,
                fix_hint=None,
            ))
        for test_id in new_ids:
            location = test_id.split("::")[0] if "::" in test_id else None
            message = test_id
            for line in output.splitlines():
                if _parse_failed_ids(line) == [test_id]:
                    message = line
                    break
            if baseline_unavailable:
                message += " baseline unavailable"
            hint = fix_hint
            if location in derived:
                hint += f"; derived_allow: {location}"
            violations.append(Violation(
                rule_id="tests.pytest_failure",
                severity="fail",
                message=message,
                location=location,
                auto_fixable=False,
                fix_hint=hint,
            ))

        return violations

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp  # no deterministic fix for test failures


# CJK detection for public-repository targets. Ranges are built from code points so
# this module itself stays ASCII (the same rule it enforces).
_CJK_RANGE_RE = re.compile(
    "["
    + chr(0x3000) + "-" + chr(0x30FF)
    + chr(0x3400) + "-" + chr(0x9FFF)
    + chr(0xF900) + "-" + chr(0xFAFF)
    + chr(0xFF00) + "-" + chr(0xFFEF)
    + chr(0xAC00) + "-" + chr(0xD7AF)
    + "]"
)
_UNICODE_ESC_RE = re.compile(r"\\[uU]([0-9a-fA-F]{4,8})")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def line_has_cjk(line: str) -> bool:
    """True when ``line`` contains CJK, literally or as a ``\\uXXXX`` escape."""
    if _CJK_RANGE_RE.search(line):
        return True

    def _decode(m: re.Match[str]) -> str:
        try:
            return chr(int(m.group(1), 16))
        except (ValueError, OverflowError):
            return ""

    return bool(_CJK_RANGE_RE.search(_UNICODE_ESC_RE.sub(_decode, line)))


def cjk_added_lines(worktree_path: Path, base_branch: str) -> list[tuple[str, int, str]]:
    """``(path, line_no, text)`` for lines added in ``origin/<base>...HEAD`` that contain CJK.

    Only added lines are scanned so pre-existing CJK never blocks a branch.
    Raises ``RuntimeError`` when git cannot produce the diff.
    """
    proc = subprocess.run(
        [
            "git", "-c", "core.quotePath=false", "diff", "-U0", "--no-color",
            "--no-ext-diff", f"origin/{base_branch}...HEAD",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False, cwd=str(worktree_path),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {proc.stderr.strip()}")
    hits: list[tuple[str, int, str]] = []
    path: str | None = None
    lineno = 0
    in_header = False
    for line in proc.stdout.splitlines():
        if line.startswith("diff --git "):
            in_header = True
            path = None
            continue
        if in_header:
            if line.startswith("+++ "):
                target = line[4:]
                path = None if target == "/dev/null" else target.removeprefix("b/")
                continue
            if not line.startswith("@@"):
                continue
            in_header = False
        m = _HUNK_HEADER_RE.match(line)
        if m:
            lineno = int(m.group(1))
            continue
        if path is None or not line.startswith("+"):
            continue
        added = line[1:]
        if line_has_cjk(added):
            hits.append((path, lineno, added))
        lineno += 1
    return hits


def external_target_state(body: str) -> Literal["external", "host", "unknown"]:
    """Classify the Issue's ``target_repo`` against the host repository.

    ``"unknown"`` when the body is blank, its leading metadata block cannot be parsed,
    or it has no ``target_repo``; ``"host"`` when ``target_repo`` equals the configured
    host repo; ``"external"`` otherwise.
    """
    from issuesmith.config import get_config
    from issuesmith.context_hook import parse_issue_metadata

    if not body.strip():
        return "unknown"
    try:
        target_repo = str(parse_issue_metadata(body).get("target_repo") or "").strip()
    except Exception:
        return "unknown"
    if not target_repo:
        return "unknown"
    if target_repo == str(get_config().repo or "").strip():
        return "host"
    return "external"


def is_external_target(body: str) -> bool:
    """True when the Issue's ``target_repo`` names a repository other than the host."""
    return external_target_state(body) == "external"


class ExternalLeakGate:
    """Check for accidental secrets or external references in changed files.

    With ``external_leak.cjk_free_external_targets`` enabled, a branch for an Issue
    whose ``target_repo`` is not the host repository must not add CJK lines
    (``external_leak.cjk_added_line``, one violation per file, not auto-fixable:
    the repair step rewrites the lines). Repositories listed in
    ``external_leak.cjk_allowed_targets`` skip the CJK added-line check.
    """

    _LEAK_PATTERNS: tuple[str, ...] = (
        r"ghp_[A-Za-z0-9]{36}",
        r"AKIA[0-9A-Z]{16}",
        r"sk-[A-Za-z0-9]{48}",
    )

    def __init__(
        self, worktree_path: Path, allow_paths: list[str], base_branch: str = "main"
    ) -> None:
        self._root = worktree_path
        self._paths = allow_paths
        self._base_branch = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        try:
            files_to_check = changed_files(self._root, self._base_branch)
        except Exception:
            files_to_check = [p for p in self._paths if (self._root / p).exists()]
        violations = []
        for p in files_to_check:
            full = self._root / p
            if not full.exists() or not full.is_file():
                continue
            try:
                text = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for pat in self._LEAK_PATTERNS:
                if re.search(pat, text):
                    violations.append(Violation(
                        rule_id="external_leak.secret_pattern",
                        severity="fail",
                        message=f"{p}: possible secret matched pattern {pat!r}",
                        location=str(p),
                        auto_fixable=False,
                        fix_hint="Remove or redact the secret before proceeding",
                    ))
                    break
        violations.extend(self._cjk_violations(body))
        return violations

    def _cjk_violations(self, body: str) -> list[Violation]:
        from issuesmith.config import get_config

        if not get_config().external_leak.cjk_free_external_targets:
            print("[external_leak] cjk: skipped (reason=disabled)", file=sys.stderr)
            return []
        state = external_target_state(body)
        if state == "host":
            print("[external_leak] cjk: skipped (reason=host_target)", file=sys.stderr)
            return []
        if state == "unknown":
            # Fail closed: an unreadable body must not look like a clean pass for external_leak.
            print("[external_leak] cjk: skipped (reason=target_unknown)", file=sys.stderr)
            return [Violation(
                rule_id="external_leak.target_unknown",
                severity="fail",
                message=(
                    "target_repo could not be determined from the Issue body; "
                    "the CJK check for external targets was not evaluated"
                ),
                location="",
                auto_fixable=False,
                fix_hint=(
                    "Issue body could not be read or has no target_repo; the CJK check "
                    "for external targets was not evaluated. Retry after the forge is "
                    "reachable or fix the metadata block"
                ),
            )]
        from issuesmith.context_hook import parse_issue_metadata

        target_repo = str(parse_issue_metadata(body).get("target_repo") or "").strip()
        if target_repo in get_config().external_leak.cjk_allowed_targets:
            print(
                "[external_leak] cjk: skipped (reason=cjk_allowed_target)",
                file=sys.stderr,
            )
            return []
        hits = cjk_added_lines(self._root, self._base_branch)
        by_file: dict[str, list[tuple[int, str]]] = {}
        for path, lineno, text in hits:
            by_file.setdefault(path, []).append((lineno, text))
        print(
            f"[external_leak] cjk: checked (target={target_repo}), "
            f"{len(hits)} CJK line(s) in {len(by_file)} file(s)",
            file=sys.stderr,
        )
        violations: list[Violation] = []
        for path, items in by_file.items():
            lines = ", ".join(str(n) for n, _ in items[:10])
            more = f" (+{len(items) - 10} more)" if len(items) > 10 else ""
            sample = items[0][1].strip()[:80]
            violations.append(Violation(
                rule_id="external_leak.cjk_added_line",
                severity="fail",
                message=f"{path}: CJK in added line(s) {lines}{more}; e.g. line {items[0][0]}: {sample}",
                location=path,
                auto_fixable=False,
                fix_hint=(
                    "This target repository is English-only: rewrite added comments, "
                    "docstrings, messages and docs in English; encode CJK test data as "
                    "ASCII (cXXXX_) and never as \\uXXXX escapes"
                ),
            ))
        return violations

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp  # cannot auto-fix secrets


class BaseFreshnessGate:
    """Check that the worktree branch is up-to-date with origin/<base>; fix via ff-merge."""

    def __init__(self, worktree_path: Path, base_branch: str) -> None:
        self._root = worktree_path
        self._base = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        success, transient_exhausted = fetch_base_gate_result(
            self._root, self._base
        )
        if not success:
            if transient_exhausted:
                return [Violation(
                    rule_id="base_freshness.fetch_transient_exhausted",
                    severity="fail",
                    message=(
                        f"git fetch origin {self._base} failed after retries "
                        "(transient ref lock)"
                    ),
                    location=None,
                    auto_fixable=False,
                    fix_hint="Re-run the step",
                )]
            return [Violation(
                rule_id="base_freshness.fetch_failed",
                severity="fail",
                message=f"git fetch origin {self._base} failed",
                location=None,
                auto_fixable=False,
                fix_hint=f"Manually fetch origin/{self._base}",
            )]
        proc2 = subprocess.run(
            ["git", "rev-list", "--count", f"HEAD..origin/{self._base}"],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )
        try:
            behind = int(proc2.stdout.strip() or "0")
        except ValueError:
            behind = 0
        if behind == 0:
            return []
        return [Violation(
            rule_id="base_freshness.behind_base",
            severity="fail",
            message=f"Branch is {behind} commit(s) behind origin/{self._base}",
            location=None,
            auto_fixable=True,
            fix_hint=f"git merge --ff-only origin/{self._base}",
        )]

    def fix(self, inp: ContractInput) -> ContractInput:
        """Catch up with origin/<base>: fast-forward, else rebase our commits on top.

        A silent ``--ff-only`` failure used to leave the branch behind while the loop
        believed the fix succeeded; with a base that moves every few seconds the
        requires loop then re-ran every gate until the task timeout. A rebase
        that conflicts is aborted and reported.
        """
        ff = subprocess.run(
            ["git", "merge", "--ff-only", f"origin/{self._base}"],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )
        if ff.returncode == 0:
            return inp
        from issuesmith.bump_commits import BumpCommitsError, drop_bump_commits_before_rebase

        try:
            drop_bump_commits_before_rebase(self._root, self._base)
        except BumpCommitsError as exc:
            raise RuntimeError(
                f"base_freshness auto-fix failed: bump commit removal failed: {exc}"
            ) from exc
        rebase = subprocess.run(
            ["git", "rebase", f"origin/{self._base}"],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )
        if rebase.returncode == 0:
            return inp
        subprocess.run(
            ["git", "rebase", "--abort"],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )
        detail = (rebase.stderr or rebase.stdout or "").strip()[-400:]
        raise RuntimeError(
            f"base_freshness auto-fix failed: ff-only and rebase onto origin/{self._base} both failed: {detail}"
        )


_IMPORTER_IMPORT_TIMEOUT_SEC = 60
_IMPORTER_IMPORT_ERRORS: tuple[str, ...] = ("ImportError", "ModuleNotFoundError", "AttributeError")
_IMPORTER_IMPORT_FIX_HINT = (
    "Update the importer to the new public names; "
    "widen allow_paths if the importer is outside them"
)


def _dotted_module_name(path: str) -> str | None:
    """`src/a/b.py` → `a.b`; `tools/x/y.py` → `tools.x.y`; `pkg/__init__.py` → `pkg`; else None."""
    src = _src_module_name(path)
    if src is not None:
        return src
    if not path.endswith(".py"):
        return None
    parts = path[:-len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or None


def _changed_modules(root: Path, base_branch: str) -> list[str]:
    """Dotted names of .py files modified/deleted/renamed vs origin/<base> (outside tests/).

    Renames contribute the old path so importers of the old name are still checked.
    """
    proc = subprocess.run(
        ["git", "diff", "--name-status", f"origin/{base_branch}...HEAD"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return []
    modules: set[str] = set()
    for line in proc.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2 or fields[0][:1] not in ("M", "D", "R"):
            continue
        path = fields[1]
        if path.startswith("tests/"):
            continue
        module = _dotted_module_name(path)
        if module:
            modules.add(module)
    return sorted(modules)


def _module_paths(module: str) -> list[str]:
    base = module.replace(".", "/")
    return [f"{base}.py", f"{base}/__init__.py", f"src/{base}.py", f"src/{base}/__init__.py"]


def _importer_modules(root: Path, module: str) -> list[str]:
    """Root-relative .py paths (outside tests/) that `import <module>` / `from <module> import`.

    Reads the working tree (no rev), so uncommitted repair edits are reflected. The module's
    own file is included while it still exists.
    """
    mod = re.escape(module)
    pattern = rf"^[[:space:]]*(from {mod} import|import {mod}([[:space:]]|$|\.|,))"
    proc = subprocess.run(
        ["git", "grep", "-l", "-E", pattern, "--", "*.py", ":!tests/**"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    paths = {p.strip() for p in proc.stdout.splitlines() if p.strip()} if proc.returncode == 0 else set()
    paths.update(p for p in _module_paths(module) if (root / p).is_file())
    return sorted(paths)


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


class ImporterImportGate:
    """Import every importer of a changed/deleted module bare (no test stubs) (#5013).

    Catches removed public names whose importers sit outside the diff: full pytest can
    pass while tests stub the missing name into the module at import time.
    """

    def __init__(self, worktree_path: Path, base_branch: str) -> None:
        self._root = worktree_path
        self._base = base_branch

    def _env(self) -> dict[str, str]:
        paths = [str(self._root)]
        if (self._root / "src").is_dir():
            paths.append(str(self._root / "src"))
        return {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        modules = _changed_modules(self._root, self._base)
        if not modules:
            return []
        importers: set[str] = set()
        for module in modules:
            importers.update(_importer_modules(self._root, module))
        env = self._env()
        violations: list[Violation] = []
        for path in sorted(importers):
            importer = _dotted_module_name(path)
            if importer is None:
                continue
            try:
                proc = subprocess.run(
                    [
                        sys.executable, "-c",
                        "import importlib, sys; importlib.import_module(sys.argv[1])",
                        importer,
                    ],
                    cwd=str(self._root), env=env,
                    capture_output=True, text=True, timeout=_IMPORTER_IMPORT_TIMEOUT_SEC,
                )
            except subprocess.TimeoutExpired:
                print(f"importer_import: timeout {importer}", file=sys.stderr)
                continue
            if proc.returncode == 0:
                continue
            stderr = proc.stderr or ""
            tail = _last_line(stderr)
            if not any(name in stderr for name in _IMPORTER_IMPORT_ERRORS):
                print(f"importer_import: skipped {importer}: {tail}", file=sys.stderr)
                continue
            violations.append(Violation(
                rule_id="importer_import.import_error",
                severity="fail",
                message=tail,
                location=path,
                auto_fixable=False,
                fix_hint=_IMPORTER_IMPORT_FIX_HINT,
            ))
        return sorted(violations, key=lambda v: v.location or "")

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp  # no deterministic fix: the repair LLM edits the importer


def _branch_diff_for_publish_checks(worktree_path: Path, base_branch: str) -> str:
    """Unified diff from merge-base to the working tree, including untracked files."""
    baseline = _baseline_ref(worktree_path, base_branch)
    proc = subprocess.run(
        ["git", "diff", baseline],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(worktree_path),
    )
    diff = proc.stdout or ""
    proc_ut = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(worktree_path),
    )
    if proc_ut.returncode == 0:
        for rel in proc_ut.stdout.splitlines():
            rel = rel.strip()
            if not rel:
                continue
            full = worktree_path / rel
            if not full.is_file():
                continue
            ni = subprocess.run(
                ["git", "diff", "--no-index", "--", "/dev/null", rel],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(worktree_path),
            )
            if ni.stdout:
                diff += ni.stdout
    try:
        versions = bump_versions_in_range(worktree_path, base_branch)
    except BumpCommitsError:
        versions = []
    return strip_bump_version_lines(diff, versions)


class PublishDiffGate:
    """Match publish P3 diff gates on the worktree branch diff (#7031)."""

    def __init__(self, worktree_path: Path, base_branch: str = "main") -> None:
        self._root = worktree_path
        self._base = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        diff = _branch_diff_for_publish_checks(self._root, self._base)
        return check_version_line_in_diff(diff) + check_test_version_exact_assert(diff)

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp


def _build_publish_diff(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> PublishDiffGate:
    return PublishDiffGate(worktree_path, base_branch)


def _load_declared_checks(worktree_path: Path):
    from issuesmith.target_checks import TargetChecksError, load_target_checks

    try:
        return load_target_checks(worktree_path)
    except TargetChecksError as exc:
        from issuesmith.gates import GateBuildError

        raise GateBuildError(str(exc), hint=exc.hint) from exc


def _build_lint(worktree_path: Path, allow_paths: list[str], base_branch: str) -> LintGate:
    declared = _load_declared_checks(worktree_path)
    if declared is not None:
        if declared.lint.command:
            from issuesmith.gates.command import CommandLintGate

            return CommandLintGate(
                worktree_path, declared.lint.command, declared.lint.fix_command
            )
        from issuesmith.target_checks import SkippedGate

        return SkippedGate("lint")
    from issuesmith.config import get_config

    lint = get_config().lint
    if lint.command:
        from issuesmith.gates.command import CommandLintGate

        return CommandLintGate(worktree_path, lint.command, lint.fix_command)
    return LintGate(worktree_path, allow_paths, base_branch)


def _build_tests(worktree_path: Path, allow_paths: list[str], base_branch: str) -> TestsGate:
    declared = _load_declared_checks(worktree_path)
    if declared is not None:
        if declared.test.command:
            from issuesmith.gates.command import CommandTestsGate

            return CommandTestsGate(
                worktree_path,
                base_branch,
                declared.test.command,
                report=declared.test.report,
                report_path=declared.test.report_path,
                flaky_reruns=0,
            )
        from issuesmith.target_checks import SkippedGate

        return SkippedGate("tests")
    from issuesmith.config import get_config

    tests = get_config().tests
    if tests.command:
        from issuesmith.gates.command import CommandTestsGate

        return CommandTestsGate(
            worktree_path,
            base_branch,
            tests.command,
            report=tests.report,
            report_path=tests.report_path,
            flaky_reruns=tests.flaky_reruns,
        )
    return TestsGate(worktree_path, base_branch=base_branch, allow_paths=allow_paths)


def _build_external_leak(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> ExternalLeakGate:
    return ExternalLeakGate(worktree_path, allow_paths, base_branch)


def _build_base_freshness(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> BaseFreshnessGate:
    return BaseFreshnessGate(worktree_path, base_branch)


def _build_importer_import(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> ImporterImportGate:
    return ImporterImportGate(worktree_path, base_branch)


# Maps gate id → factory(worktree_path, allow_paths, base_branch).
# Replaces WORKTREE_GATE_IDS: all worktree gates are discoverable and buildable from here.
WORKTREE_GATES: dict[str, object] = {
    "lint": _build_lint,
    "tests": _build_tests,
    "external_leak": _build_external_leak,
    "base_freshness": _build_base_freshness,
    "importer_import": _build_importer_import,
    "publish_diff": _build_publish_diff,
}

__all__ = [
    "changed_files",
    "untracked_files",
    "derive_static_test_allow_paths",
    "derive_static_ledger_allow_paths",
    "derive_test_allow_paths",
    "derive_ledger_allow_paths",
    "derive_doc_allow_paths",
    "check_derived_test_guard",
    "LintGate",
    "TestsGate",
    "ExternalLeakGate",
    "line_has_cjk",
    "cjk_added_lines",
    "external_target_state",
    "is_external_target",
    "BaseFreshnessGate",
    "ImporterImportGate",
    "PublishDiffGate",
    "WORKTREE_GATES",
    "_run_pytest",
    "_parse_failed_ids",
    "_func_id",
    "_baseline_failed_func_ids",
]
