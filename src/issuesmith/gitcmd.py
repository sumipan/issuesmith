"""Run git in a worktree and return the completed process without raising.

The module also owns the parsing of NUL-separated (``-z``) git output, which
always carries literal path names (no quoting or octal escapes).
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def run_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def nul_fields(stdout: str) -> list[str]:
    """Return the non-empty fields of NUL-terminated git output."""
    return [f for f in stdout.split("\0") if f]


def status_z_entries(stdout: str) -> list[tuple[str, str]]:
    """Return ``(xy, path)`` for each entry of ``git status --porcelain -z``.

    For renames and copies ``path`` is the new path; the original path field is consumed.
    """
    fields = stdout.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(fields):
        raw = fields[i]
        i += 1
        if not raw:
            continue
        if len(raw) < 4:
            logger.warning("skipping malformed git status entry: %r", raw)
            continue
        xy, path = raw[:2], raw[3:]
        if "R" in xy or "C" in xy:
            i += 1
        entries.append((xy, path))
    return entries


def grep_z_lines(stdout: str) -> list[tuple[str, str]]:
    """Return ``(path, line_body)`` for ``git grep -n -z`` records (``path\0lineno\0body\n``)."""
    rows: list[tuple[str, str]] = []
    pos = 0
    n = len(stdout)
    while pos < n:
        if stdout[pos] == "\n":
            pos += 1
            continue
        a = stdout.find("\0", pos)
        nl = stdout.find("\n", pos)
        if nl >= 0 and (a < 0 or nl < a):
            logger.warning("skipping malformed git grep record: %r", stdout[pos:nl])
            pos = nl + 1
            continue
        b = stdout.find("\0", a + 1) if a >= 0 else -1
        if a < 0 or b < 0:
            logger.warning("skipping malformed git grep record: %r", stdout[pos:])
            break
        end = stdout.find("\n", b + 1)
        if end < 0:
            end = n
        rows.append((stdout[pos:a], stdout[b + 1 : end]))
        pos = end + 1
    return rows


def name_status_z_pairs(stdout: str) -> list[tuple[str, str]]:
    """Return ``(status, path)`` for ``git diff --name-status -z --no-renames`` output."""
    fields = [f for f in stdout.split("\0") if f]
    pairs: list[tuple[str, str]] = []
    for i in range(0, len(fields), 2):
        if i + 1 >= len(fields):
            logger.warning("skipping git name-status entry without a path: %r", fields[i])
            break
        pairs.append((fields[i], fields[i + 1]))
    return pairs
