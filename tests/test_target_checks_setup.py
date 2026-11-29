"""Target-repo setup declaration (.issuesmith/checks.yaml setup) — refs #8281."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.gates.command import run_command
from issuesmith.target_checks import (
    CHECKS_RELPATH,
    TargetSetupError,
    ensure_setup,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _init_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-b", "main")
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "T")
    (wt / "README.md").write_text("init\n", encoding="utf-8")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "init")
    return wt


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_ensure_setup_runs_once_and_returns_abs_path(tmp_path: Path) -> None:
    """Refs #8281 AC1 — setup command runs once; path entries are absolute."""
    worktree = _init_worktree(tmp_path)
    _write_checks(
        worktree,
        {
            "setup": {
                "command": [
                    "python3",
                    "-c",
                    "open('made.txt', 'a').write('x')",
                ],
                "path": ["bin"],
            },
        },
    )
    first = ensure_setup(worktree)
    second = ensure_setup(worktree)
    assert first == second == (worktree.resolve() / "bin",)
    assert (worktree / "made.txt").read_text(encoding="utf-8") == "x"


def test_ensure_setup_reruns_when_input_changes(tmp_path: Path) -> None:
    """Refs #8281 AC2 — input content change invalidates setup stamp and re-runs."""
    worktree = _init_worktree(tmp_path)
    inp = worktree / "stamp.txt"
    inp.write_text("a", encoding="utf-8")
    _write_checks(
        worktree,
        {
            "setup": {
                "command": [
                    "python3",
                    "-c",
                    "open('made.txt', 'a').write('x')",
                ],
                "inputs": ["stamp.txt"],
            },
        },
    )
    ensure_setup(worktree)
    inp.write_text("b", encoding="utf-8")
    ensure_setup(worktree)
    assert (worktree / "made.txt").read_text(encoding="utf-8") == "xx"


def test_ensure_setup_nonzero_exit_raises(tmp_path: Path) -> None:
    """Refs #8281 AC3 — nonzero setup exit becomes TargetSetupError (CommandStartError)."""
    worktree = _init_worktree(tmp_path)
    _write_checks(
        worktree,
        {
            "setup": {
                "command": ["python3", "-c", "raise SystemExit(1)"],
            },
        },
    )
    with pytest.raises(TargetSetupError) as exc_info:
        ensure_setup(worktree)
    assert isinstance(exc_info.value, TargetSetupError)
    assert "1" in str(exc_info.value)


def test_run_command_prepends_setup_path(tmp_path: Path) -> None:
    """Refs #8281 AC5 — run_command puts declared setup.path first on PATH."""
    worktree = _init_worktree(tmp_path)
    bin_dir = worktree / "bin"
    bin_dir.mkdir()
    _write_checks(worktree, {"setup": {"path": ["bin"]}})
    rc, output = run_command(
        worktree,
        ["python3", "-c", "import os; print(os.environ['PATH'])"],
    )
    assert rc == 0
    first = output.strip().split(":")[0]
    assert first == str(bin_dir.resolve())
