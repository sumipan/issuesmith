#!/usr/bin/env python3
"""Deterministic pyproject.toml version bump for issuesmith publish (#2766).

Y on B1–B4 (breaking commits, export removal, incompatible signatures, entry-point
changes); otherwise Z. Never touches the X (major) digit.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

# type!: or type(scope)!: — Conventional Commits breaking subject line
_CC_BREAKING_SUBJECT = re.compile(r"^[a-z]+(?:\([^)]+\))?!:")
# BREAKING CHANGE: or BREAKING-CHANGE: footer trailer
_CC_BREAKING_FOOTER = re.compile(r"^BREAKING[- ]CHANGE:", re.MULTILINE)
# Subjects of publish-made bump commits (same value as publish._BUMP_SUBJECT_PREFIX;
# defined here because this module also runs as a standalone script).
_BUMP_COMMIT_PREFIX = "chore: bump version to "
_ENTRY_SECTION = re.compile(
    r"^\[project\.(?:scripts|entry-points(?:\.[^\]]+)?)\]\s*$"
)
_ENTRY_KEY = re.compile(r"^([+-])\s*([A-Za-z0-9_.-]+)\s*=")
_VERSION_RE = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)
_UNRELEASED_HEADING = re.compile(r"^## \[?Unreleased\]?\s*$")
_RELEASE_HEADING = re.compile(r"^## (v?)\d+\.\d+\.\d+( - \d{4}-\d{2}-\d{2})?\s*$")
_CC_SUBJECT = re.compile(
    r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*(?P<desc>.+)$"
)
_SKIP_CHANGELOG_TYPES = frozenset({"test", "ci", "style", "wip"})
_CHANGELOG_SECTION_ORDER = ("Added", "Changed", "Fixed")
# Same ranges as issuesmith.gates.worktree._CJK_RANGE_RE; kept local so this
# module can run as a standalone script without importing gates.
_CJK_RE = re.compile(
    "["
    + "".join(
        bytes.fromhex(start).decode("utf-8")
        + "-"
        + bytes.fromhex(end).decode("utf-8")
        for start, end in (
            ("e38080", "e383bf"),
            ("e39080", "e9bfbf"),
            ("efa480", "efabbf"),
            ("efbc80", "efbfaf"),
            ("eab080", "ed9eaf"),
        )
    )
    + "]"
)


def _has_cjk(text: str) -> bool:
    """True when ``text`` contains a CJK character (literal only, no escapes)."""
    return _CJK_RE.search(text) is not None


@dataclass(frozen=True)
class BumpDecision:
    bump_type: str  # "Y" | "Z"
    reason_code: str
    reason: str


def _run_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        check=False,
    )


@dataclass(frozen=True)
class _ExportSurface:
    names: set[str]
    func_args: dict[str, ast.arguments]


def _all_names(source: str) -> set[str] | None:
    """Return module-level literal ``__all__`` names, or None when unreadable."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    names: set[str] | None = None
    for node in tree.body:
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets_all = any(
                isinstance(part, ast.Name) and part.id == "__all__"
                for target in node.targets
                for part in ast.walk(target)
            )
            if not targets_all:
                continue
            if len(node.targets) != 1:
                return None
            target = node.targets[0]
            if not isinstance(target, ast.Name) or target.id != "__all__":
                return None
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            if not isinstance(node.target, ast.Name) or node.target.id != "__all__":
                continue
            value = node.value
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            return None
        else:
            continue
        if names is not None or value is None:
            return None
        parsed = _literal_export_names(value)
        if parsed is None:
            return None
        names = parsed
    if names is None:
        return None
    return names


def _literal_export_names(node: ast.expr) -> set[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        elts = node.elts
    else:
        return None
    names: set[str] = set()
    for elt in elts:
        if not (
            isinstance(elt, ast.Constant)
            and isinstance(elt.value, str)
        ):
            return None
        names.add(elt.value)
    return names


def _parse_export_surface(source: str) -> _ExportSurface | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    export_names: set[str] | None = None
    for node in tree.body:
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            if any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            ):
                value = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            value = node.value
        if value is None:
            continue
        parsed = _literal_export_names(value)
        if parsed is None:
            return None
        export_names = parsed
    if export_names is None:
        export_names = set()
    func_args: dict[str, ast.arguments] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in export_names:
                func_args[node.name] = node.args
    return _ExportSurface(export_names, func_args)


def _git_show(worktree: Path, rev: str, path: str) -> str | None:
    proc = _run_git(worktree, "show", f"{rev}:{path}")
    if proc.returncode != 0:
        return None
    return proc.stdout


def _changed_src_py_files(worktree: Path, base: str) -> list[str]:
    proc = _run_git(
        worktree,
        "diff",
        "--name-only",
        "--no-renames",
        f"{base}..HEAD",
        "--",
    )
    if proc.returncode != 0:
        return []
    return [
        p
        for p in proc.stdout.splitlines()
        if p.startswith("src/") and p.endswith(".py")
    ]


def _all_changes(worktree: Path, base: str) -> tuple[set[str], set[str]]:
    """Return ``(gained, lost)`` export names from literal ``__all__`` diffs (#8469)."""
    proc = _run_git(
        worktree,
        "diff",
        "--name-status",
        "--no-renames",
        f"{base}..HEAD",
        "--",
        "src",
    )
    if proc.returncode != 0:
        return set(), set()
    gained: set[str] = set()
    lost: set[str] = set()
    for line in proc.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        status, path = parts[0], parts[1]
        if not path.startswith("src/") or not path.endswith(".py"):
            continue
        before: set[str]
        after: set[str]
        if status == "A":
            head = _git_show(worktree, "HEAD", path)
            if head is None:
                continue
            parsed = _all_names(head)
            if parsed is None:
                continue
            before = set()
            after = parsed
        elif status == "D":
            old = _git_show(worktree, base, path)
            if old is None:
                continue
            parsed = _all_names(old)
            if parsed is None:
                continue
            before = parsed
            after = set()
        else:
            old = _git_show(worktree, base, path)
            head = _git_show(worktree, "HEAD", path)
            if old is None or head is None:
                continue
            before_names = _all_names(old)
            after_names = _all_names(head)
            if before_names is None or after_names is None:
                continue
            before = before_names
            after = after_names
        gained |= after - before
        lost |= before - after
    return gained, lost


def _positional_slots(args: ast.arguments) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for a in args.posonlyargs:
        out.append((a.arg, "posonly"))
    for a in args.args:
        out.append((a.arg, "arg"))
    return out


def _positional_has_default(args: ast.arguments, index: int) -> bool:
    slots = args.posonlyargs + args.args
    if index >= len(slots):
        return False
    if not args.defaults:
        return False
    first_with_default = len(slots) - len(args.defaults)
    return index >= first_with_default


def _kw_has_default(args: ast.arguments, name: str) -> bool:
    for idx, a in enumerate(args.kwonlyargs):
        if a.arg == name:
            return args.kw_defaults[idx] is not None
    return False


def _signatures_compatible(base: ast.arguments, head: ast.arguments) -> bool:
    base_pos = _positional_slots(base)
    head_pos = _positional_slots(head)
    if len(head_pos) < len(base_pos):
        return False
    if head_pos[: len(base_pos)] != base_pos:
        return False
    for i in range(len(base_pos)):
        if _positional_has_default(base, i) and not _positional_has_default(head, i):
            return False
    for i in range(len(base_pos), len(head_pos)):
        if not _positional_has_default(head, i):
            return False
    base_kw = {a.arg for a in base.kwonlyargs}
    head_kw = {a.arg for a in head.kwonlyargs}
    if not base_kw <= head_kw:
        return False
    for name in base_kw:
        if _kw_has_default(base, name) and not _kw_has_default(head, name):
            return False
    for name in head_kw - base_kw:
        if not _kw_has_default(head, name):
            return False
    if base.vararg and not head.vararg:
        return False
    if base.kwarg and not head.kwarg:
        return False
    return True


def _check_b2_b3(worktree: Path, base: str) -> BumpDecision | None:
    for path in sorted(_changed_src_py_files(worktree, base)):
        base_src = _git_show(worktree, base, path)
        head_src = _git_show(worktree, "HEAD", path)
        if base_src is None or head_src is None:
            continue
        base_surface = _parse_export_surface(base_src)
        head_surface = _parse_export_surface(head_src)
        if base_surface is None or head_surface is None:
            continue
        for name in sorted(base_surface.names & head_surface.names):
            base_args = base_surface.func_args.get(name)
            head_args = head_surface.func_args.get(name)
            if base_args is None or head_args is None:
                continue
            if not _signatures_compatible(base_args, head_args):
                return BumpDecision(
                    "Y",
                    "B3",
                    f"B3 — incompatible signature ({path}::{name})",
                )
    return None


def _iter_pyproject_lines(diff: str) -> list[str]:
    in_file = False
    lines: list[str] = []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_file = "pyproject.toml" in line
            continue
        if line.startswith("+++ b/"):
            in_file = line[6:].endswith("pyproject.toml")
            continue
        if not in_file:
            continue
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        lines.append(line)
    return lines


def _check_b4(diff: str) -> BumpDecision | None:
    """Detect entry-points / [project.scripts] key remove/change."""
    section: str | None = None
    # Track keys relative to current section using +/- lines only.
    # For context-aware section: also track unchanged section headers (space prefix).
    added: set[tuple[str, str]] = set()
    removed: set[tuple[str, str]] = set()

    # Re-scan with section tracking including context lines
    in_file = False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            in_file = "pyproject.toml" in raw
            section = None
            continue
        if raw.startswith("+++ b/"):
            in_file = raw[6:].endswith("pyproject.toml")
            section = None
            continue
        if not in_file:
            continue
        if raw.startswith("+++") or raw.startswith("---") or raw.startswith("@@"):
            continue
        if not raw:
            continue
        sign = raw[0]
        body = raw[1:]
        if _ENTRY_SECTION.match(body.strip()):
            if sign in " +-":
                section = body.strip()
            continue
        if section is None:
            continue
        if sign not in "+-":
            continue
        m = _ENTRY_KEY.match(raw)
        if not m:
            continue
        key = (section, m.group(2))
        if m.group(1) == "+":
            added.add(key)
        else:
            removed.add(key)

    only_removed = removed - added
    if only_removed:
        sec, name = sorted(only_removed)[0]
        return BumpDecision("Y", "B4", f"B4 — entry-point key removed ({sec} {name})")

    # same key both removed and added → value change counts as B4
    changed = added & removed
    if changed:
        # Need to verify values actually differ — if both present, treat as change
        sec, name = sorted(changed)[0]
        return BumpDecision("Y", "B4", f"B4 — entry-point key changed ({sec} {name})")

    return None


def _check_b1(worktree: Path, base: str) -> BumpDecision | None:
    """Conventional Commits breaking markers only; publish bump commits are skipped (#4508)."""
    hit = BumpDecision("Y", "B1", "B1 — commit message indicates breaking change")
    subjects = _run_git(worktree, "log", f"{base}..HEAD", "--format=%s")
    if subjects.returncode != 0:
        return None
    for subject in subjects.stdout.splitlines():
        if subject.startswith(_BUMP_COMMIT_PREFIX):
            continue
        if _CC_BREAKING_SUBJECT.match(subject):
            return hit
    bodies = _run_git(worktree, "log", f"{base}..HEAD", "--format=%B")
    if bodies.returncode != 0:
        return None
    if _CC_BREAKING_FOOTER.search(bodies.stdout):
        return hit
    return None


def decide_bump(worktree: Path, base: str) -> BumpDecision:
    """Return Y/Z decision. On unparseable / missing diff → Z."""
    try:
        b1 = _check_b1(worktree, base)
        if b1:
            return b1

        all_gained, all_lost = _all_changes(worktree, base)
        if all_gained:
            return BumpDecision(
                "Y",
                "A2",
                f"A2 — __all__ gained {sorted(all_gained)!r}",
            )

        if all_lost:
            return BumpDecision(
                "Y",
                "B2",
                f"B2 — __all__ lost {sorted(all_lost)!r}",
            )

        b2b3 = _check_b2_b3(worktree, base)
        if b2b3:
            return b2b3

        diff_proc = _run_git(worktree, "diff", f"{base}..HEAD", "--")
        if diff_proc.returncode != 0:
            return BumpDecision("Z", "Z", "Z — diff unavailable; defaulting to Z")
        diff = diff_proc.stdout
        if not diff.strip():
            return BumpDecision("Z", "Z", "Z — empty diff")

        b4 = _check_b4(diff)
        if b4:
            return b4

        return BumpDecision("Z", "Z", "Z — no breaking export / entry-point change")
    except Exception as exc:  # noqa: BLE001 — fail soft to Z
        return BumpDecision("Z", "Z", f"Z — decision error ({exc}); defaulting to Z")


def apply_bump(content: str, bump_type: str) -> tuple[str, str, str] | None:
    """Return (new_content, old_ver, new_ver) or None if version missing."""
    match = _VERSION_RE.search(content)
    if not match:
        return None
    old_ver = match.group(1)
    parts = old_ver.split(".")
    if len(parts) < 3:
        return None
    # Never touch X; only rewrite Y/Z (and keep any trailing segments dropped)
    x, y, z = parts[0], parts[1], parts[2]
    # strip pep440 local/dev suffixes from z for arithmetic
    z_num = re.match(r"^(\d+)", z)
    if not z_num:
        return None
    y_i = int(y)
    z_i = int(z_num.group(1))
    if bump_type == "Y":
        y_i += 1
        z_i = 0
    else:
        z_i += 1
    new_ver = f"{x}.{y_i}.{z_i}"
    new_content = _VERSION_RE.sub(f'version = "{new_ver}"', content, count=1)
    return new_content, old_ver, new_ver


def collect_commit_subjects(worktree: Path, base: str) -> list[str]:
    """Return commit subjects in ``base..HEAD``, oldest first (#7433)."""
    proc = _run_git(worktree, "log", "--no-merges", "--reverse", "--format=%s", f"{base}..HEAD")
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for subject in proc.stdout.splitlines():
        if subject.startswith(_BUMP_COMMIT_PREFIX):
            continue
        out.append(subject)
    return out


def changelog_entries(subjects: list[str]) -> dict[str, list[str]]:
    """Map Conventional Commit subjects to Keep-a-Changelog sections (#7433)."""
    buckets: dict[str, list[str]] = {name: [] for name in _CHANGELOG_SECTION_ORDER}
    seen: set[str] = set()
    for subject in subjects:
        body: str
        section: str
        m = _CC_SUBJECT.match(subject)
        if m:
            kind = m.group("type").lower()
            if kind in _SKIP_CHANGELOG_TYPES:
                continue
            desc = m.group("desc")
            if m.group("scope"):
                desc = f"{m.group('scope')}: {desc}"
            if m.group("bang"):
                desc = f"**Breaking:** {desc}"
            if kind == "feat":
                section = "Added"
            elif kind == "fix":
                section = "Fixed"
            else:
                section = "Changed"
            body = desc
        else:
            section = "Changed"
            body = subject
        if body in seen:
            continue
        seen.add(body)
        buckets[section].append(body)
    return {key: buckets[key] for key in _CHANGELOG_SECTION_ORDER if buckets[key]}


def _normalize_changelog_fragment(text: str) -> str:
    return re.sub(r"\s+", " ", text).casefold().strip()


def _dedupe_changelog_entries(
    entries: dict[str, list[str]], unreleased_text: str
) -> dict[str, list[str]]:
    norm_body = _normalize_changelog_fragment(unreleased_text)
    out: dict[str, list[str]] = {}
    for section in _CHANGELOG_SECTION_ORDER:
        items = entries.get(section)
        if not items:
            continue
        kept: list[str] = []
        for item in items:
            norm_item = _normalize_changelog_fragment(item)
            if norm_item and norm_item in norm_body:
                continue
            kept.append(item)
        if kept:
            out[section] = kept
    return out


def _merge_entries_into_middle(
    middle: list[str], entries: dict[str, list[str]]
) -> list[str]:
    lines = list(middle)
    for section in _CHANGELOG_SECTION_ORDER:
        items = entries.get(section)
        if not items:
            continue
        heading = f"### {section}"
        idx = next((i for i, line in enumerate(lines) if line.strip() == heading), None)
        if idx is not None:
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].startswith("### ") or lines[j].startswith("## "):
                    end = j
                    break
            insert_at = end
            while insert_at > idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            for item in items:
                lines.insert(insert_at, f"- {item}\n")
                insert_at += 1
        else:
            if lines and lines[-1].strip():
                lines.append("\n")
            lines.append(f"### {section}\n")
            lines.append("\n")
            for item in items:
                lines.append(f"- {item}\n")
    if lines and lines[-1].strip():
        lines.append("\n")
    return lines


def fold_unreleased(
    text: str,
    version: str,
    today: date,
    *,
    entries: dict[str, list[str]] | None = None,
) -> str | None:
    """Insert a release heading right under the Unreleased heading (#5042).

    The Unreleased body ends up under the new release heading. Only two lines are
    inserted, so the diff has zero deleted lines. Returns None when there is no
    Unreleased heading or its body is blank.
    """
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if _UNRELEASED_HEADING.match(line)), None
    )
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    middle = lines[start + 1 : end]
    original_has_body = any(line.strip() for line in middle)
    if entries:
        filtered = _dedupe_changelog_entries(entries, "".join(middle))
        if not filtered and not original_has_body:
            return None
        if filtered:
            middle = _merge_entries_into_middle(middle, filtered)
    elif not original_has_body:
        return None

    lines[start + 1 : end] = middle

    release = next(
        (m for line in lines[start + 1 :] if (m := _RELEASE_HEADING.match(line))), None
    )
    if release is None:
        heading = f"## {version} - {today.isoformat()}"
    else:
        heading = f"## {release.group(1)}{version}"
        if release.group(2):
            heading += f" - {today.isoformat()}"
    lines[start + 1 : start + 1] = ["\n", f"{heading}\n"]
    return "".join(lines)


def run_bump(worktree: Path, base: str) -> int:
    pyproject = worktree / "pyproject.toml"
    if not pyproject.is_file():
        print("VERSION_BUMP_TYPE: Z")
        print("VERSION_BUMP_REASON: Z — pyproject.toml missing; skip")
        return 0

    decision = decide_bump(worktree, base)
    print(f"VERSION_BUMP_TYPE: {decision.bump_type}")
    print(f"VERSION_BUMP_REASON: {decision.reason}")

    content = pyproject.read_text(encoding="utf-8")
    applied = apply_bump(content, decision.bump_type)
    if applied is None:
        print("pyproject.toml: version field not found, skipping bump", file=sys.stderr)
        return 0

    new_content, old_ver, new_ver = applied
    if new_content == content:
        return 0

    pyproject.write_text(new_content, encoding="utf-8")
    to_add = ["pyproject.toml"]
    folded = None
    skipped_subjects: list[str] = []
    changelog = worktree / "CHANGELOG.md"
    if changelog.is_file():
        changelog_text = changelog.read_text(encoding="utf-8")
        subjects = collect_commit_subjects(worktree, base)
        if _has_cjk(changelog_text):
            for_subject = subjects
        else:
            for_subject = []
            for subject in subjects:
                if _has_cjk(subject):
                    skipped_subjects.append(subject)
                else:
                    for_subject.append(subject)
        changelog_map = changelog_entries(for_subject)
        folded = fold_unreleased(
            changelog_text,
            new_ver,
            date.today(),
            entries=changelog_map or None,
        )
        if folded is not None:
            changelog.write_text(folded, encoding="utf-8")
            to_add.append("CHANGELOG.md")
    add = _run_git(worktree, "add", *to_add)
    if add.returncode != 0:
        print(add.stderr, file=sys.stderr)
        return 1
    msg = f"chore: bump version to {new_ver} ({decision.bump_type}: {decision.reason})"
    commit = _run_git(worktree, "commit", "-m", msg)
    if commit.returncode != 0:
        print(commit.stderr, file=sys.stderr)
        return 1
    print(f"pyproject.toml: {decision.bump_type}-bumped {old_ver} → {new_ver}")
    if folded is not None:
        print(f"CHANGELOG_FOLDED: {new_ver}")
    for subject in skipped_subjects:
        print(f"CHANGELOG_SKIPPED_SUBJECT: {subject}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from issuesmith.cli_errors import ContractParser

    parser = ContractParser(command="version-bump", description=__doc__)
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--base", required=True)
    args = parser.parse_args(argv)
    return run_bump(Path(args.worktree), args.base)


if __name__ == "__main__":
    sys.exit(main())
