"""CLI regression tests for config extract-line listing (refs #8767)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"


def _pythonpath() -> str:
    existing = os.environ.get("PYTHONPATH", "")
    return str(SRC_PATH) + (f":{existing}" if existing else "")


def _run_extract_line(dest: str, *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "issuesmith",
            "config",
            "extract-line",
            "develop",
            dest,
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": _pythonpath()},
    )


def _stdout_relative_paths(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.strip()]


def test_extract_line_with_relative_destination_prints_relative_paths(
    tmp_path: Path,
) -> None:
    """refs #8767 AC-1: relative dest prints sorted relative paths and exits 0."""
    proc = _run_extract_line(".", cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = _stdout_relative_paths(proc.stdout)
    assert lines == sorted(lines)
    assert lines
    assert all(not Path(line).is_absolute() for line in lines)
    written = {
        p.relative_to(tmp_path).as_posix()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    assert set(lines) == written
    for rel in lines:
        assert (tmp_path / rel).is_file(), rel


def test_extract_line_through_symlink_prints_relative_paths(
    tmp_path: Path,
) -> None:
    """refs #8767 AC-2: symlink dest prints relative paths without absolute stdout."""
    real = tmp_path / "real_host"
    real.mkdir()
    link = tmp_path / "via_link"
    link.symlink_to(real, target_is_directory=True)
    proc = _run_extract_line(str(link.absolute()), cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = _stdout_relative_paths(proc.stdout)
    assert lines
    assert lines == sorted(lines)
    assert all(not Path(line).is_absolute() for line in lines)
    assert str(link) not in proc.stdout
    assert str(real) not in proc.stdout
    written = {
        p.relative_to(link).as_posix() for p in link.rglob("*") if p.is_file()
    }
    assert set(lines) == written
    for rel in lines:
        assert (link / rel).is_file(), rel
