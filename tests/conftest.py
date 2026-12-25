"""Shared test fixtures.

Every test runs isolated from ambient configuration: no ``ISSUESMITH_CONFIG``,
no config discovered from the working directory or the package location, and
an empty config cache. Tests that need a config take ``tmp_config`` (or write
their own file and set the env var with ``monkeypatch``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith import config as config_mod
from issuesmith import env as env_mod

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(env_mod.CONFIG, raising=False)
    monkeypatch.setattr(
        config_mod,
        "_PACKAGE_FILE",
        tmp_path / "_no_pkg" / "src" / "issuesmith" / "config.py",
    )
    monkeypatch.chdir(tmp_path)
    config_mod.reset_config_cache()
    yield
    config_mod.reset_config_cache()


@pytest.fixture
def tmp_config(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Copy of the bundled config in ``tmp_path``, selected via the env var."""
    path = tmp_path / "issuesmith.yaml"
    path.write_text((pytestconfig.rootpath / BUNDLED).read_text())
    monkeypatch.setenv(env_mod.CONFIG, str(path))
    config_mod.reset_config_cache()
    return path
