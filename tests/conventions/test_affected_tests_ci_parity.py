"""The affected-tests stage must fail on collection errors, as CI does."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_BROKEN = "from tests.test_alpha import helper\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    repo = tmp_path / "sample"
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    (repo / "tests" / "test_alpha.py").write_text(
        "def helper():\n    return 1\n\n\ndef test_alpha():\n    assert helper() == 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_beta.py").write_text(
        "def test_beta():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _run(repo: Path, tmp_path: Path, pytestconfig: pytest.Config) -> tuple[int, Path]:
    script = pytestconfig.rootpath / ".issuesmith" / "affected_tests.py"
    junit = tmp_path / "junit.xml"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ISSUESMITH_FAILED_JUNIT_CASES", "PYTEST_ADDOPTS")
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "-q",
            f"--junitxml={junit}",
            "-o",
            "junit_family=xunit1",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    return proc.returncode, junit


def test_untracked_broken_file_fails(
    sample: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    (sample / "tests" / "test_gamma.py").write_text(_BROKEN, encoding="utf-8")
    code, _ = _run(sample, tmp_path, pytestconfig)
    assert code != 0


def test_broken_file_on_base_fails_and_selected_tests_do_not_run(
    sample: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    (sample / "tests" / "test_gamma.py").write_text(_BROKEN, encoding="utf-8")
    _git(sample, "add", "-A")
    _git(sample, "commit", "-q", "-m", "broken")
    _git(sample, "update-ref", "refs/remotes/origin/main", "HEAD")
    beta = sample / "tests" / "test_beta.py"
    beta.write_text(beta.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    code, junit = _run(sample, tmp_path, pytestconfig)
    report = junit.read_text(encoding="utf-8")
    assert code != 0
    assert "<error" in report
    assert "test_gamma" in report
    assert "test_beta" not in report


def test_clean_sample_without_selection_passes(
    sample: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    code, junit = _run(sample, tmp_path, pytestconfig)
    assert code == 0
    assert junit.is_file()


def test_clean_sample_with_selection_passes(
    sample: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    beta = sample / "tests" / "test_beta.py"
    beta.write_text(beta.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    code, junit = _run(sample, tmp_path, pytestconfig)
    assert code == 0
    assert junit.is_file()
