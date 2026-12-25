"""Run git in a worktree and return the completed process without raising."""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        check=False,
    )
