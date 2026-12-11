"""steps: config — unset keeps current behavior; custom values apply to dispatch."""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock, patch

import pytest
import yaml

from issuesmith.config import ConfigError, get_config, load_config, reset_config_cache
from issuesmith.ops import dispatch as dispatch_mod


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"labels": []}
    with patch.object(dispatch_mod, "get_forge", return_value=fake_forge):
        yield
    reset_config_cache()
    # restore dispatch override used by legacy tests / this module
    dispatch_mod._STEP_MODULES = None


def _write_config(tmp_path, monkeypatch, payload: dict) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def test_load_without_steps_yields_empty_mapping(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    assert get_config().steps == {}




def test_default_steps_has_no_m2_role_dispatch(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    cfg = load_config()

    assert "m2-role-dispatch" not in cfg.steps










def test_unknown_step_returns_empty_config_without_warning(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    resolved = dispatch_mod.resolve_step_config("some-new-step")
    assert resolved.module == ""
    assert resolved.template is None


def test_unregistered_step_runs_bash_template(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    called: dict[str, object] = {}

    def fake_bash(step_id: str, context: dict[str, str]) -> int:
        called["step_id"] = step_id
        called["context"] = context
        return 0

    monkeypatch.setattr(dispatch_mod, "_run_bash_step", fake_bash)

    rc = dispatch_mod.main(
        [
            "some-new-step",
            "issue_number=1",
            "base_branch=main",
            "handler_name=x",
            "is_cross_repo=false",
            "target_clone_path=",
            "source=",
            "workflow_name=issuesmith",
        ]
    )
    assert rc == 0
    assert called["step_id"] == "some-new-step"


def test_unregistered_step_missing_template_raises_andon(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    with patch.object(dispatch_mod, "map_step_result", return_value=1) as mock_map:
        rc = dispatch_mod.main(
            [
                "missing-template-step",
                "issue_number=1",
                "base_branch=main",
                "handler_name=x",
                "is_cross_repo=false",
                "target_clone_path=",
                "source=",
                "workflow_name=issuesmith",
            ]
        )
    assert rc == 1
    result = mock_map.call_args[0][0]
    assert result.status == "andon"
    assert result.andon is not None
    assert "not in config.steps" in result.andon.summary
    assert "missing-template-step" in result.andon.summary


def test_registered_step_import_failure_raises_andon(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "broken-step": {"module": "nonexistent.module"},
            },
        },
    )

    def fake_import(name: str):
        raise ImportError(f"No module named {name!r}")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setattr(dispatch_mod.importlib, "import_module", fake_import)

    with patch.object(dispatch_mod, "map_step_result", return_value=1) as mock_map:
        rc = dispatch_mod.main(
            [
                "broken-step",
                "issue_number=1",
                "base_branch=main",
                "handler_name=x",
                "is_cross_repo=false",
                "target_clone_path=",
                "source=",
                "workflow_name=issuesmith",
            ]
        )
    assert rc == 1
    result = mock_map.call_args[0][0]
    assert result.status == "andon"
    assert result.andon is not None
    assert "could not be imported" in result.andon.summary
    assert "broken-step" in result.andon.summary
    assert "nonexistent.module" in result.andon.summary


def test_registered_step_missing_run_raises_andon(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "no-run-step": {"module": "mod.without.run"},
            },
        },
    )

    fake_mod = type("mod", (), {})

    def fake_import(name: str):
        if name == "mod.without.run":
            return fake_mod
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setattr(dispatch_mod.importlib, "import_module", fake_import)

    with patch.object(dispatch_mod, "map_step_result", return_value=1) as mock_map:
        rc = dispatch_mod.main(
            [
                "no-run-step",
                "issue_number=1",
                "base_branch=main",
                "handler_name=x",
                "is_cross_repo=false",
                "target_clone_path=",
                "source=",
                "workflow_name=issuesmith",
            ]
        )
    assert rc == 1
    result = mock_map.call_args[0][0]
    assert result.status == "andon"
    assert result.andon is not None
    assert "has no run()" in result.andon.summary
    assert "no-run-step" in result.andon.summary


def test_redo_on_conflict_accepts_forward_module_step_reference(tmp_path, monkeypatch):
    """Refs sumipan/nexus#8023 AC15."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "merge": {
                    "module": "issuesmith.lines.develop.merge",
                    "redo_on_conflict": "pin",
                },
                "pin": {"module": "issuesmith.lines.develop.pin"},
            },
        },
    )
    cfg = load_config()
    assert cfg.steps["merge"].redo_on_conflict == "pin"


def test_redo_on_conflict_rejects_invalid_values_and_references(tmp_path, monkeypatch):
    """Refs sumipan/nexus#8023 AC16."""
    base = {"repo": "example/app"}

    _write_config(
        tmp_path,
        monkeypatch,
        {**base, "steps": {"m": {"module": "x", "redo_on_conflict": 3}}},
    )
    with pytest.raises(ConfigError, match="redo_on_conflict"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        {**base, "steps": {"m": {"module": "x", "redo_on_conflict": ""}}},
    )
    with pytest.raises(ConfigError, match="redo_on_conflict"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        {**base, "steps": {"m": {"module": "x", "redo_on_conflict": "nope"}}},
    )
    with pytest.raises(ConfigError, match="nope"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        {
            **base,
            "steps": {
                "m": {"module": "x", "redo_on_conflict": "llm"},
                "llm": {"template": "t.md"},
            },
        },
    )
    with pytest.raises(ConfigError, match="no module"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        {**base, "steps": {"m": {"module": "x", "redo_on_conflict": "m"}}},
    )
    with pytest.raises(ConfigError, match="must not reference itself"):
        load_config()


def test_recover_template_rejects_non_string(tmp_path, monkeypatch):
    """Refs #9454 — recover_template must be a non-empty string."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {"design": {"recover_template": 1}},
        },
    )
    with pytest.raises(ConfigError, match="recover_template"):
        load_config()


def test_step_without_module_returns_andon_broken(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "llm-only": {"module": None, "template": "design.md"},
            },
        },
    )
    with patch.object(dispatch_mod, "map_step_result", return_value=1) as mock_map:
        rc = dispatch_mod.main(
            [
                "llm-only",
                "issue_number=1",
                "base_branch=main",
                "handler_name=x",
                "is_cross_repo=false",
                "target_clone_path=",
                "source=",
                "workflow_name=issuesmith",
            ]
        )
    assert rc == 1
    result = mock_map.call_args[0][0]
    assert result.status == "andon"
    assert result.andon is not None
    assert "no module" in result.andon.summary
