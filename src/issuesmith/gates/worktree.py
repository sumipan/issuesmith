"""Worktree gates: external_leak, base_freshness (#3626), publish_diff (#7031).

Lint and tests gates are built from the target repo declaration (``.issuesmith/checks.yaml``)
or skipped when absent (#8350, #8372).
"""
from __future__ import annotations

import ast
import fnmatch
import logging
import posixpath
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Literal, Sequence

from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.design_lint_rules import check_version_line_in_diff
from issuesmith.gates.base import ContractInput
from issuesmith.gitcmd import nul_fields, status_z_entries
from issuesmith.worktree import fetch_base_gate_result

logger = logging.getLogger(__name__)

WIP_TRAILER = "Issuesmith-Wip: true"
_WIP_GREP = f"--grep=^{WIP_TRAILER}$"

if TYPE_CHECKING:
    from issuesmith.gates.command import CommandLintGate, CommandTestsGate
    from issuesmith.target_checks import SkippedGate

_CHANGED_FILES_EXCLUDE_PREFIXES: tuple[str, ...] = ("jobs/", "logs/", ".pipeline-state/")


def _base_compare_error(base_branch: str, purpose: str, detail: str = ""):
    """Build the error every gate raises when origin/<base_branch> cannot be read."""
    from issuesmith.gates import GateBuildError

    remote_ref = f"origin/{base_branch}"
    message = f"cannot read {remote_ref} to {purpose}"
    detail = detail.strip()[-300:].strip()
    if detail:
        message += f": {detail}"
    return GateBuildError(message, hint=f"fetch {remote_ref} in the worktree")


def changed_files(worktree_path: Path, base_branch: str) -> list[str]:
    """Return sorted changed files vs origin/<base_branch> plus uncommitted/untracked.

    Excludes files under jobs/, logs/, .pipeline-state/, and deleted files.

    Raises GateBuildError when git cannot compare with origin/<base_branch> or
    `git status` fails.
    """
    committed: set[str] = set()
    proc = subprocess.run(
        ["git", "diff", "--name-only", "-z", f"origin/{base_branch}...HEAD"],
        capture_output=True, text=True, check=False,
        cwd=str(worktree_path),
    )
    if proc.returncode != 0:
        raise _base_compare_error(base_branch, "list changed files", proc.stderr)
    committed.update(nul_fields(proc.stdout))

    status_files: set[str] = set()
    proc2 = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True, text=True, check=False,
        cwd=str(worktree_path),
    )
    if proc2.returncode != 0:
        from issuesmith.gates import GateBuildError

        raise GateBuildError(
            f"git status failed in {worktree_path}: {proc2.stderr.strip()[-300:]}",
            hint="check that the worktree is a readable git checkout",
        )
    status_files.update(path for _xy, path in status_z_entries(proc2.stdout))

    all_files = committed | status_files
    return sorted(
        f for f in all_files
        if not any(f.startswith(p) for p in _CHANGED_FILES_EXCLUDE_PREFIXES)
        and (worktree_path / f).exists()
    )


def _name_status_z_entries(stdout: str) -> list[tuple[str, str, str | None]]:
    """Parse `git diff --name-status -z` into (status, path, old_path).

    For R/C entries ``path`` is the new path and ``old_path`` the source.
    """
    entries: list[tuple[str, str, str | None]] = []
    tokens = stdout.split("\0")
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status[0] in "RC":
            if i + 2 < len(tokens) and tokens[i + 1] and tokens[i + 2]:
                entries.append((status, tokens[i + 2], tokens[i + 1]))
            i += 3
            continue
        if i + 1 < len(tokens) and tokens[i + 1]:
            entries.append((status, tokens[i + 1], None))
        i += 2
    return entries


def deleted_files(worktree_path: Path, base_branch: str) -> list[str]:
    """Return sorted paths present at merge-base(HEAD, origin/<base>) that are gone now.

    Covers committed and uncommitted deletions and the old path of a rename. Excludes
    jobs/, logs/, .pipeline-state/ and paths that exist in the worktree. Raises
    GateBuildError when git cannot compare with origin/<base_branch>.
    """
    mb = subprocess.run(
        ["git", "merge-base", "HEAD", f"origin/{base_branch}"],
        capture_output=True, text=True, check=False, cwd=str(worktree_path),
    )
    base = mb.stdout.strip()
    if mb.returncode != 0 or not base:
        raise _base_compare_error(base_branch, "list deleted files", mb.stderr)
    proc = subprocess.run(
        ["git", "diff", "--name-status", "--find-renames", "-z", base, "--"],
        capture_output=True, text=True, check=False, cwd=str(worktree_path),
    )
    if proc.returncode != 0:
        raise _base_compare_error(base_branch, "list deleted files", proc.stderr)
    gone: set[str] = set()
    for status, path, old_path in _name_status_z_entries(proc.stdout):
        if status == "D":
            gone.add(path)
        elif status.startswith("R") and old_path:
            gone.add(old_path)
    return sorted(
        f for f in gone
        if not any(f.startswith(p) for p in _CHANGED_FILES_EXCLUDE_PREFIXES)
        and not (worktree_path / f).exists()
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
    return {path for xy, path in status_z_entries(proc.stdout) if xy == "??"}
def untracked_or_ignored(worktree_path: Path, paths: Iterable[str]) -> set[str]:
    """Return the subset of ``paths`` that is untracked or ignored by git.

    Untracked paths come from :func:`untracked_files`; ignored paths from one
    ``git check-ignore -z --stdin`` run (no ``--no-index``, so tracked files stay).
    Git failures keep every path out of the result.
    """
    wanted = {p for p in paths if p}
    if not wanted:
        return set()
    result = wanted & untracked_files(worktree_path)
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            input="\0".join(sorted(wanted)) + "\0",
            capture_output=True,
            text=True,
            check=False,
            cwd=str(worktree_path),
        )
    except OSError:
        return result
    if proc.returncode == 0:
        result.update(e for e in proc.stdout.split("\0") if e in wanted)
    return result


def count_commits_excluding_wip(worktree: Path, rev_range: str) -> int:
    """Count commits in ``rev_range``, excluding wip preservation commits."""
    proc = subprocess.run(
        [
            "git",
            "rev-list",
            "--count",
            "--invert-grep",
            _WIP_GREP,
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


def undo_wip_commits(worktree: Path, base_ref: str) -> int:
    """Move preserved wip commits at the branch tip back into the working tree.

    While HEAD is a wip preservation commit (trailer ``Issuesmith-Wip: true``) and is not
    reachable from ``base_ref``, run ``git reset --mixed HEAD~1``. Returns how many commits
    were undone. Stops at the first normal commit; wip commits below it stay. On a git
    failure it logs a warning, stops and leaves HEAD where it is.
    """
    undone = 0

    def _git(*args: str, timeout: int = 10) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    while True:
        try:
            ahead = _git("rev-list", "--count", f"{base_ref}..HEAD")
            if ahead.returncode != 0:
                logger.warning(
                    "undo of wip commit at %s skipped: %s",
                    worktree,
                    ahead.stderr.strip()[-300:],
                )
                return undone
            try:
                if int(ahead.stdout.strip() or "0") == 0:
                    return undone
            except ValueError:
                logger.warning(
                    "undo of wip commit at %s skipped: unexpected rev-list output %r",
                    worktree,
                    ahead.stdout.strip()[:100],
                )
                return undone
            message = _git("log", "-1", "--format=%B", "HEAD")
            if message.returncode != 0:
                logger.warning(
                    "undo of wip commit at %s skipped: %s",
                    worktree,
                    message.stderr.strip()[-300:],
                )
                return undone
            if WIP_TRAILER not in (line.strip() for line in message.stdout.splitlines()):
                return undone
            reset = _git("reset", "--mixed", "-q", "HEAD~1")
            if reset.returncode != 0:
                logger.warning(
                    "undo of wip commit at %s skipped: %s",
                    worktree,
                    reset.stderr.strip()[-300:],
                )
                return undone
            undone += 1
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("undo of wip commit at %s skipped: %s", worktree, exc)
            return undone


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
    except Exception as exc:
        logger.warning(
            "git merge-base HEAD %s failed in %s; using %s as baseline: %s",
            remote,
            root,
            remote,
            exc,
        )
    return remote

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
    for status, path, old_path in _name_status_z_entries(proc.stdout):
        if status in ("A", "D"):
            paths.add(path)
        elif status.startswith("R"):
            paths.update(p for p in (old_path, path) if p)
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
        ["git", "grep", "-l", "-z", "-E", pattern, f"origin/{base_branch}", "--", "src/**/*.py"],
        capture_output=True, text=True, check=False, cwd=str(root),
    )
    if proc.returncode != 0:
        return set()
    rev_prefix = f"origin/{base_branch}:"
    paths: set[str] = set()
    for p in nul_fields(proc.stdout):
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
    """Check changed files for accidental secret patterns (e.g. GitHub tokens)."""

    _LEAK_PATTERNS: tuple[str, ...] = (
        r"xox[abpr]-[A-Za-z0-9-]+",
        r"xapp-[A-Za-z0-9-]+",
        r"ghp_[A-Za-z0-9]{36}",
        r"gh[os]_[A-Za-z0-9]{36,}",
        r"github_pat_[A-Za-z0-9_]{20,}",
        r"AIza[0-9A-Za-z_-]{35}",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}",
        r"(?<![A-Za-z0-9])sk-proj-[A-Za-z0-9_-]{20,}",
        r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}",
        r"AKIA[0-9A-Z]{16}",
        r"x-access-token:[A-Za-z0-9_]{20,}@",
    )

    def __init__(
        self, worktree_path: Path, allow_paths: list[str], base_branch: str = "main"
    ) -> None:
        self._root = worktree_path
        self._base_branch = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        files_to_check = changed_files(self._root, self._base_branch)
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
        return violations

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp  # cannot auto-fix secrets


_CATCH_UP_TEMP_SUBJECT = "issuesmith base_freshness: uncommitted changes"


class BaseFreshnessGate:
    """Check origin/<base> is merged in without merge commits; rebase fixes lag."""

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
        rebase_hint = f"git rebase origin/{self._base}"
        proc_merges = subprocess.run(
            [
                "git",
                "rev-list",
                "--merges",
                "--abbrev-commit",
                f"origin/{self._base}..HEAD",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(self._root),
        )
        if proc_merges.returncode != 0:
            raise _base_compare_error(
                self._base, "compare HEAD with it", proc_merges.stderr
            )
        merge_shas = [
            line.strip() for line in proc_merges.stdout.splitlines() if line.strip()
        ]
        if merge_shas:
            shas = ", ".join(merge_shas)
            base_ref = f"origin/{self._base}"
            return [Violation(
                rule_id="base_freshness.merge_commit",
                severity="fail",
                message=(
                    f"Work branch contains merge commit(s): {shas}. "
                    f"Do not merge {base_ref} into the work branch. "
                    f"The gate rebases onto {base_ref} (`{rebase_hint}`), "
                    "which drops the merge commits."
                ),
                location=None,
                auto_fixable=True,
                fix_hint=rebase_hint,
            )]
        proc2 = subprocess.run(
            ["git", "rev-list", "--count", f"HEAD..origin/{self._base}"],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )
        try:
            if proc2.returncode != 0:
                raise ValueError(proc2.stderr)
            behind = int(proc2.stdout.strip())
        except ValueError:
            raise _base_compare_error(
                self._base, "compare HEAD with it", proc2.stderr
            ) from None
        if behind == 0:
            return []
        return [Violation(
            rule_id="base_freshness.behind_base",
            severity="fail",
            message=f"Branch is {behind} commit(s) behind origin/{self._base}",
            location=None,
            auto_fixable=True,
            fix_hint=f"git rebase origin/{self._base}",
        )]

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True, text=True, check=False,
            cwd=str(self._root),
        )

    def _rebase_in_progress(self) -> bool:
        for name in ("rebase-merge", "rebase-apply"):
            proc = self._git("rev-parse", "--git-path", name)
            if proc.returncode != 0:
                continue
            path = Path(proc.stdout.strip())
            if not path.is_absolute():
                path = self._root / path
            if path.exists():
                return True
        return False

    def _catch_up_violation(self, rule_id: str, message: str) -> Violation:
        return Violation(
            rule_id=rule_id,
            severity="fail",
            message=message,
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )

    def fix(self, inp: ContractInput) -> ContractInput:
        """Rebase onto origin/<base>; uncommitted tracked changes are kept.

        Uncommitted changes go into a temporary commit for the rebase and come back
        uncommitted afterwards (no ``--autostash``: ``refs/stash`` is shared by all
        worktrees of a clone). A failed rebase is aborted, HEAD and uncommitted changes
        are restored, and ``AutoFixIncomplete`` reports ``rebase_conflict`` or
        ``rebase_failed``.
        """
        from issuesmith.repair import AutoFixIncomplete

        base_ref = f"origin/{self._base}"
        old_head = self._git("rev-parse", "HEAD").stdout.strip()
        status = self._git("status", "--porcelain", "--untracked-files=no")
        temp_commit = False
        if status.returncode == 0 and status.stdout.strip():
            self._git("add", "-u")
            commit = self._git(
                "commit", "--no-verify", "-q", "-m", _CATCH_UP_TEMP_SUBJECT
            )
            if commit.returncode != 0:
                self._git("reset", "-q")
                detail = (commit.stderr or commit.stdout or "").strip()[-400:]
                raise AutoFixIncomplete([self._catch_up_violation(
                    "base_freshness.rebase_failed",
                    f"Could not commit uncommitted changes before rebasing onto "
                    f"{base_ref}: {detail}",
                )])
            temp_commit = True

        rebase = self._git("rebase", base_ref)
        if rebase.returncode == 0:
            if temp_commit:
                subject = self._git("log", "-1", "--format=%s").stdout.strip()
                if subject == _CATCH_UP_TEMP_SUBJECT:
                    self._git("reset", "-q", "HEAD~1")
            return inp

        unmerged_proc = self._git("diff", "--name-only", "--diff-filter=U")
        unmerged = sorted({
            line.strip() for line in unmerged_proc.stdout.splitlines() if line.strip()
        })
        abort_error = ""
        if self._rebase_in_progress():
            abort = self._git("rebase", "--abort")
            if abort.returncode != 0:
                abort_error = (abort.stderr or abort.stdout or "").strip()[-400:]
        if temp_commit and old_head:
            self._git("reset", "-q", old_head)

        if unmerged:
            message = (
                f"Rebase onto {base_ref} conflicts in: {', '.join(unmerged)}. "
                "The rebase was aborted; HEAD and uncommitted changes are unchanged. "
                f"Resolve in the worktree {self._root} with `git rebase {base_ref}`, "
                "then resume the step."
            )
            if abort_error:
                message += f" git rebase --abort failed: {abort_error}"
            raise AutoFixIncomplete([self._catch_up_violation(
                "base_freshness.rebase_conflict", message
            )])
        detail = (rebase.stderr or rebase.stdout or "").strip()[-400:]
        message = f"Rebase onto {base_ref} failed: {detail}"
        if abort_error:
            message += f" git rebase --abort failed: {abort_error}"
        raise AutoFixIncomplete([self._catch_up_violation(
            "base_freshness.rebase_failed", message
        )])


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
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(worktree_path),
    )
    if proc_ut.returncode == 0:
        for rel in nul_fields(proc_ut.stdout):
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
    return diff


class PublishDiffGate:
    """Match publish P3 diff gates on the worktree branch diff (#7031)."""

    def __init__(self, worktree_path: Path, base_branch: str = "main") -> None:
        self._root = worktree_path
        self._base = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        diff = _branch_diff_for_publish_checks(self._root, self._base)
        return check_version_line_in_diff(diff)

    def fix(self, inp: ContractInput) -> ContractInput:
        return inp


def _build_publish_diff(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> PublishDiffGate:
    return PublishDiffGate(worktree_path, base_branch)


_CHECKS_RELPATH = ".issuesmith/checks.yaml"


def _load_declared_checks(worktree_path: Path, base_branch: str):
    from issuesmith.target_checks import TargetChecksError, load_target_checks, parse_target_checks

    remote_ref = f"origin/{base_branch}"
    verified = subprocess.run(
        [
            "git",
            "-C",
            str(worktree_path),
            "rev-parse",
            "--verify",
            "--quiet",
            f"{remote_ref}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if verified.returncode != 0:
        raise _base_compare_error(base_branch, f"load {_CHECKS_RELPATH}")

    try:
        if _exists_on_base(worktree_path, base_branch, _CHECKS_RELPATH):
            shown = subprocess.run(
                [
                    "git",
                    "-C",
                    str(worktree_path),
                    "show",
                    f"{remote_ref}:{_CHECKS_RELPATH}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if shown.returncode != 0:
                raise _base_compare_error(base_branch, f"load {_CHECKS_RELPATH}")
            return parse_target_checks(shown.stdout)
        return load_target_checks(worktree_path)
    except TargetChecksError as exc:
        from issuesmith.gates import GateBuildError

        raise GateBuildError(str(exc), hint=exc.hint) from exc


def _build_lint(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> CommandLintGate | SkippedGate:
    declared = _load_declared_checks(worktree_path, base_branch)
    if declared is not None:
        if declared.lint.command:
            from issuesmith.gates.command import CommandLintGate

            return CommandLintGate(
                worktree_path,
                declared.lint.command,
                declared.lint.fix_command,
                base_branch=base_branch,
                report=declared.lint.report,
                report_path=declared.lint.report_path,
            )
        from issuesmith.target_checks import SkippedGate

        return SkippedGate("lint")
    from issuesmith.target_checks import SkippedGate

    return SkippedGate("lint", reason="no_declaration")


def _build_tests(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> CommandTestsGate | SkippedGate:
    declared = _load_declared_checks(worktree_path, base_branch)
    if declared is not None:
        if declared.test.command:
            from issuesmith.gates.command import CommandTestsGate

            return CommandTestsGate(
                worktree_path,
                base_branch,
                declared.test.command,
                report=declared.test.report,
                report_path=declared.test.report_path,
                allow_paths=allow_paths,
            )
        from issuesmith.target_checks import SkippedGate

        return SkippedGate("tests")
    from issuesmith.target_checks import SkippedGate

    return SkippedGate("tests", reason="no_declaration")


def _build_external_leak(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> ExternalLeakGate:
    return ExternalLeakGate(worktree_path, allow_paths, base_branch)


def _build_base_freshness(
    worktree_path: Path, allow_paths: list[str], base_branch: str
) -> BaseFreshnessGate:
    return BaseFreshnessGate(worktree_path, base_branch)


WORKTREE_GATES: dict[str, object] = {
    "lint": _build_lint,
    "tests": _build_tests,
    "external_leak": _build_external_leak,
    "base_freshness": _build_base_freshness,
    "publish_diff": _build_publish_diff,
}

__all__ = [
    "changed_files",
    "deleted_files",
    "untracked_files",
    "untracked_or_ignored",
    "WIP_TRAILER",
    "count_commits_excluding_wip",
    "undo_wip_commits",
    "derive_static_test_allow_paths",
    "derive_static_ledger_allow_paths",
    "check_derived_test_guard",
    "ExternalLeakGate",
    "external_target_state",
    "is_external_target",
    "BaseFreshnessGate",
    "PublishDiffGate",
    "WORKTREE_GATES",
]
