"""Tests for config show CLI and required repo / empty supported_repos default (#3081)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from issuesmith import cli
from issuesmith.config import get_config, load_config, reset_config_cache

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"

_REPO_REQUIRED_MSG = r"issuesmith\.yaml.*repo: owner/name"

_MINIMAL_PHASES = [
    {"name": "draft", "role": "design", "entry_step": "b1", "handler": "brushup"},
]


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


def _pythonpath() -> str:
    existing = os.environ.get("PYTHONPATH", "")
    return str(SRC_PATH) + (f":{existing}" if existing else "")


def _write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict) -> Path:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return cfg_path


def _isolate_no_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISSUESMITH_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "issuesmith.config._package_fallback_yaml",
        lambda: tmp_path / "missing-issuesmith.yaml",
    )


def test_get_config_requires_repo(tmp_path, monkeypatch):
    """get_config() raises an explicit error when issuesmith.yaml has no repo:."""
    _write_config(tmp_path, monkeypatch, {"timezone": "UTC"})
    with pytest.raises(ValueError, match=_REPO_REQUIRED_MSG):
        get_config()


def test_load_config_requires_repo_when_missing_file(tmp_path, monkeypatch):
    """Missing config file (builtin path) still errors when repo is unset."""
    _isolate_no_config(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=_REPO_REQUIRED_MSG):
        load_config()


def test_supported_repos_default_empty_when_repo_set(tmp_path, monkeypatch):
    """Default supported_repos when unset is an empty frozenset."""
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    cfg = get_config()
    assert cfg.repo == "example/app"
    assert cfg.supported_repos == frozenset()


def test_config_schema_prints_json_schema(tmp_path, monkeypatch, capsys) -> None:
    """Refs #8167 — config schema prints draft 2020-12 JSON without loading host config."""
    missing = tmp_path / "missing-issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(missing))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["config", "schema"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert isinstance(payload.get("properties"), dict)


def test_config_schema_cli_missing_config_file(tmp_path, monkeypatch) -> None:
    """Refs #8167 — config schema succeeds when ISSUESMITH_CONFIG points at a missing file."""
    env = os.environ.copy()
    env["ISSUESMITH_CONFIG"] = str(tmp_path / "does-not-exist.yaml")
    env["PYTHONPATH"] = _pythonpath()
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "schema"],
        env=env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload.get("properties")


_REMOVED_SCHEMA_KEYS: list[tuple[tuple[str, ...], str]] = [
    (("properties",), "merge"),
    (("properties",), "name"),
    (("properties", "scope_size", "properties"), "enabled"),
    (("properties", "scope_size", "properties"), "atomic_phrases"),
    (("properties", "scope_size", "properties"), "delete_with_new"),
    (("properties", "scope_size", "properties"), "exclude_prefixes"),
    (("properties", "scope_size", "properties"), "max_slices"),
    (("properties", "andon", "properties"), "causes"),
    (("properties", "andon", "properties"), "auto_rerun_max"),
    (("properties", "concurrency", "properties"), "strict_order"),
    (("properties", "derived_allow", "properties"), "enabled"),
    (
        ("properties", "engines", "additionalProperties", "properties"),
        "pause_ttl_sec",
    ),
    (
        (
            "properties",
            "andon",
            "properties",
            "auto_answer",
            "items",
            "properties",
            "match",
            "properties",
        ),
        "kind",
    ),
    (
        (
            "properties",
            "andon",
            "properties",
            "auto_answer",
            "items",
            "properties",
            "match",
            "properties",
        ),
        "step",
    ),
    (("properties", "milestone_chain", "properties"), "auto_close_parent"),
    (("properties", "paths", "properties"), "brake_state"),
    (("properties", "paths", "properties"), "diagnoses"),
    (("properties", "scope_coupling", "properties"), "data_file_tests"),
    (
        (
            "properties",
            "steps",
            "additionalProperties",
            "properties",
            "review",
            "properties",
        ),
        "tier",
    ),
    (("properties", "version", "properties"), "bump_command"),
]


def _schema_section(schema: dict, path: tuple[str, ...]) -> dict:
    node: object = schema
    for key in path:
        node = node[key]  # type: ignore[index]
    assert isinstance(node, dict)
    return node


def test_removed_keys_absent_from_schema_and_show(tmp_path, monkeypatch, capsys) -> None:
    """Refs #8473 — removed keys are absent from config schema and config show output."""
    from issuesmith.schemas import load_schema

    schema = load_schema("issuesmith-config")
    for path, key in _REMOVED_SCHEMA_KEYS:
        section = _schema_section(schema, path)
        props = section.get("properties")
        if isinstance(props, dict):
            assert key not in props, f"schema still has {key!r} at {'.'.join(path)}"
        elif path == ("properties",):
            assert key not in section, f"schema top-level still has {key!r}"

    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": list(_MINIMAL_PHASES),
        },
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["config", "show"])
    assert exc_info.value.code == 0
    show = json.loads(capsys.readouterr().out)
    for section, key in (
        ("scope_size", "enabled"),
        ("scope_size", "max_slices"),
        ("version", "bump_command"),
        ("derived_allow", "enabled"),
        ("concurrency", "strict_order"),
        ("andon", "causes"),
        ("andon", "auto_rerun_max"),
        ("milestone_chain", "auto_close_parent"),
        ("scope_coupling", "data_file_tests"),
        ("paths", "diagnoses"),
    ):
        assert key not in show.get(section, {}), f"config show has {section}.{key}"
    assert "merge" not in show




