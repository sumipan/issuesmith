from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from issuesmith.config import ConfigError, load_config

CONFIG_DEPENDENT_FILES = [
    "tests/test_repair_reentry.py",
    "tests/test_paths_env_removed.py",
]


def test_config_dependent_files_pass_alone(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("ISSUESMITH_CONFIG", "PYTEST_ADDOPTS")}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(tmp_path / "inner"),
            *CONFIG_DEPENDENT_FILES,
        ],
        cwd=pytestconfig.rootpath,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-1000:]


def test_load_config_without_config_is_not_found() -> None:
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert exc.value.code == "NOT_FOUND"
