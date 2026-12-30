"""``ensure_setup`` runs a failing setup command once more before giving up."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from issuesmith import target_checks
from issuesmith.target_checks import TargetSetupError, ensure_setup

SCRIPT = """
import sys, pathlib
counter = pathlib.Path("counter.txt")
with counter.open("a") as fh:
    fh.write("x\\n")
runs = len(counter.read_text().splitlines())
mode = sys.argv[1]
if mode == "fail_once":
    if runs == 1:
        print("x" * 3000 + "first-run-marker")
    sys.exit(1 if runs == 1 else 0)
if mode == "always_fail":
    print("setup-output-marker")
    sys.exit(3)
if mode == "hang":
    import time
    time.sleep(60)
"""


def _repo(tmp_path: Path, mode: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".issuesmith").mkdir()
    doc = {"setup": {"command": [sys.executable, "-c", SCRIPT, mode]}}
    (root / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(doc))
    return root


def _runs(root: Path) -> int:
    return len((root / "counter.txt").read_text().splitlines())


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []
    monkeypatch.setattr(target_checks, "_sleep", calls.append)
    return calls


def test_fail_then_pass_retries_once(
    tmp_path: Path, sleeps: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, "fail_once")
    ensure_setup(root)
    assert _runs(root) == 2
    assert sleeps == [target_checks._SETUP_RETRY_WAIT_SEC]
    err = capsys.readouterr().err
    assert len([ln for ln in err.splitlines() if "retrying" in ln]) == 1
    after = err.split("retrying", 1)[1].split("\n", 1)[1]
    assert "first-run-marker" in after
    assert len(after) <= target_checks._OUTPUT_TAIL + 1
    assert after.rstrip("\n").endswith("first-run-marker")
    # Stamp written: a further call does not run the command again.
    ensure_setup(root)
    assert _runs(root) == 2


def test_always_failing_setup_raises_after_two_attempts(
    tmp_path: Path, sleeps: list[float]
) -> None:
    root = _repo(tmp_path, "always_fail")
    with pytest.raises(TargetSetupError) as info:
        ensure_setup(root)
    assert _runs(root) == 2
    message = str(info.value)
    assert "exit code 3" in message
    assert "after 2 attempts" in message
    assert "setup-output-marker" in message


def test_timeout_is_not_retried(
    tmp_path: Path, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target_checks, "_setup_command_timeout_sec", lambda: 0.5)
    root = _repo(tmp_path, "hang")
    with pytest.raises(TargetSetupError, match="timed out"):
        ensure_setup(root)
    assert sleeps == []
