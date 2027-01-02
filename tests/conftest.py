"""Shared test fixtures.

Every test runs isolated from ambient configuration: no ``ISSUESMITH_CONFIG``,
no config discovered from the working directory or the package location, and
an empty config cache. Tests that need a config take ``tmp_config`` (or write
their own file and set the env var with ``monkeypatch``). Every ``GHDAG_*``
environment variable is removed too, so the forge is chosen only by
``.ghdag/config.yml`` (see ``use_local_forge``).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from issuesmith import comment_trust as comment_trust_mod
from issuesmith import config as config_mod
from issuesmith import env as env_mod
from issuesmith import target_checks as target_checks_mod

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in [n for n in os.environ if n.startswith("GHDAG_")]:
        monkeypatch.delenv(name)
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


@pytest.fixture(autouse=True)
def _no_setup_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the wait between setup attempts off the real clock."""
    monkeypatch.setattr(target_checks_mod, "_sleep", lambda seconds: None)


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


@pytest.fixture
def use_local_forge(tmp_path: Path) -> Callable[..., Path]:
    """Select the local forge through ``.ghdag/config.yml``; return its root."""

    def _use(root: Path | None = None, *, project_dir: Path | None = None) -> Path:
        forge_root = Path(root if root is not None else tmp_path / "forge").absolute()
        path = (project_dir or Path.cwd()) / ".ghdag" / "config.yml"
        data = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
        data["forge"] = "local"
        data["forge_root"] = str(forge_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data))
        return forge_root

    return _use


@pytest.fixture
def local_forge_root(use_local_forge: Callable[..., Path]) -> Path:
    return use_local_forge()


@pytest.fixture(autouse=True)
def _reset_comment_trust_cache():
    comment_trust_mod.reset_trust_cache()
    yield
    comment_trust_mod.reset_trust_cache()
