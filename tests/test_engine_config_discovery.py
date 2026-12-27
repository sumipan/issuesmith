"""The engine finds its config through ``config.current_config_path``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from issuesmith import config as config_mod
from issuesmith import engine
from issuesmith import env as env_vars
from issuesmith.config import ConfigError


def test_missing_env_config_file_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(env_vars.CONFIG, str(tmp_path / "missing.yaml"))
    config_mod.reset_config_cache()
    with pytest.raises(ConfigError) as exc:
        engine._configured_engine_roles()
    assert exc.value.code == "NOT_FOUND"


def test_no_config_anywhere_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(env_vars.CONFIG, raising=False)
    monkeypatch.chdir(tmp_path)
    config_mod.reset_config_cache()
    with pytest.raises(ConfigError) as exc:
        engine._configured_engine_roles()
    assert exc.value.code == "NOT_FOUND"


def test_configured_roles_are_the_declared_subset(tmp_config: Path) -> None:
    tmp_config.write_text(
        "engines:\n"
        "  design:\n"
        "    heavy: [[claude, claude-opus-5-5]]\n"
        "    timeout_sec: 1800\n"
    )
    config_mod.reset_config_cache()
    assert engine._configured_engine_roles() == frozenset({"design"})


def test_child_env_sets_config_path_from_env(tmp_config: Path) -> None:
    with engine._engine_child_env("design", ()):
        assert os.environ["ISSUESMITH_CONFIG"] == str(tmp_config.resolve())


def test_child_env_sets_config_path_from_upward_search(
    tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    sub = root / "a" / "b"
    sub.mkdir(parents=True)
    cfg = root / "issuesmith.yaml"
    cfg.write_text(
        (pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml")
        .read_text()
    )
    monkeypatch.delenv(env_vars.CONFIG, raising=False)
    monkeypatch.chdir(sub)
    config_mod.reset_config_cache()
    with engine._engine_child_env("design", ()):
        assert os.environ["ISSUESMITH_CONFIG"] == str(cfg.resolve())
