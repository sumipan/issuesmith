"""Config unknown keys and milestone_chain.child_priority validation (#8142)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, load_config, reset_config_cache

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"

_MINIMAL_PHASE = {
    "name": "draft",
    "role": "design",
    "entry_step": "b1",
    "handler": "brushup",
}


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


def _write_config(tmp_path, monkeypatch, payload: dict) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _base_payload(**extra: object) -> dict:
    return {"repo": "example/app", "phases": [_MINIMAL_PHASE], **extra}


def _assert_unknown(exc: ConfigError, *, path_fragment: str, hint_fragment: str | None = None):
    assert exc.code == "CONFIG_UNKNOWN_KEY"
    assert path_fragment in exc.message
    assert exc.hint is not None and exc.hint.startswith("Allowed:")
    if hint_fragment is not None:
        assert hint_fragment in exc.hint


def test_top_level_unknown_key_raises(monkeypatch, tmp_path):
    """Refs sumipan/issuesmith#8142 — unknown top-level key is CONFIG_UNKNOWN_KEY."""
    _write_config(tmp_path, monkeypatch, _base_payload(patrol=True))
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    _assert_unknown(exc_info.value, path_fragment="patrol")


def test_triage_config_type_removed():
    """Refs sumipan/issuesmith#8161 — TriageConfig is not part of the public config API."""
    import issuesmith.config as cfgmod

    assert not hasattr(cfgmod, "TriageConfig")


def test_triage_section_is_unknown_key(monkeypatch, tmp_path):
    """Refs sumipan/issuesmith#8161 — top-level triage: is CONFIG_UNKNOWN_KEY."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(triage={"enabled": True}),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    exc = exc_info.value
    assert exc.code == "CONFIG_UNKNOWN_KEY"
    assert "triage" in exc.message


def test_paths_triage_log_is_unknown_key(monkeypatch, tmp_path):
    """Refs sumipan/issuesmith#8161 — paths.triage_log is CONFIG_UNKNOWN_KEY."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(paths={"queue": "jobs/q.jsonl", "triage_log": "jobs/t.jsonl"}),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    exc = exc_info.value
    assert exc.code == "CONFIG_UNKNOWN_KEY"
    assert "paths.triage_log" in exc.message


@pytest.mark.parametrize(
    "extra,path_fragment",
    [
        (
            {
                "engines": {
                    "design": {
                        "heavy": [["claude", "m"]],
                        "timeout_sec": 60,
                        "bogus": 1,
                    }
                }
            },
            "engines.design.bogus",
        ),
        (
            {
                "phases": [
                    {
                        **_MINIMAL_PHASE,
                        "extra_phase_key": True,
                    }
                ]
            },
            "phases[0].extra_phase_key",
        ),
        (
            {"steps": {"p1": {"module": "m", "unknown_step_field": 1}}},
            "steps.p1.unknown_step_field",
        ),
        ({"scope_gate": {"enabled": True, "bogus": 1}}, "scope_gate.bogus"),
        ({"milestone_chain": {"enabled": True, "bogus": 1}}, "milestone_chain.bogus"),
        ({"observe": {"stall_minutes": 1, "bogus": 1}}, "observe.bogus"),
        ({"concurrency": {"default": 1, "bogus": 1}}, "concurrency.bogus"),
        ({"paths": {"queue": "jobs/q.jsonl", "bogus": "x"}}, "paths.bogus"),
    ],
)
def test_section_unknown_keys_raise(
    monkeypatch, tmp_path, extra: dict, path_fragment: str
):
    """Refs #8142 — each listed section rejects unknown keys with CONFIG_UNKNOWN_KEY."""
    _write_config(tmp_path, monkeypatch, _base_payload(**extra))
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    _assert_unknown(exc_info.value, path_fragment=path_fragment)


def test_metrics_unknown_key_uses_config_unknown_key(monkeypatch, tmp_path):
    """Refs #8142 — formerly ad-hoc metrics rejection uses CONFIG_UNKNOWN_KEY."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(metrics={"done_step": "merge", "bogus": 1}),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    _assert_unknown(exc_info.value, path_fragment="metrics.bogus")


def test_two_unknown_keys_in_one_section(monkeypatch, tmp_path):
    """Refs #8142 — multiple unknown keys appear in one error message."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(metrics={"done_step": "merge", "bogus_a": 1, "bogus_b": 2}),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    msg = exc_info.value.message
    assert "metrics.bogus_a" in msg
    assert "metrics.bogus_b" in msg
    assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"


def test_child_priority_invalid_value(monkeypatch, tmp_path):
    """Refs #8142 — milestone_chain.child_priority must be high, normal, or low."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(milestone_chain={"child_priority": "urgent"}),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    exc = exc_info.value
    assert exc.code == "INVALID_VALUE"
    assert exc.hint == "Allowed: high, low, normal"


def test_repo_issuesmith_yaml_loads(monkeypatch):
    """Refs #8142 — repository issuesmith.yaml loads without error."""
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(REPO_ROOT / "issuesmith.yaml"))
    reset_config_cache()
    cfg = load_config()
    assert cfg.repo == "sumipan/issuesmith"


def test_config_show_unknown_key_cli_exit_and_stderr(monkeypatch, tmp_path):
    """Refs #8142 — config show reports CONFIG_UNKNOWN_KEY on stderr, exit 1."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(_base_payload(patrol=True)), encoding="utf-8")
    env = os.environ.copy()
    env["ISSUESMITH_CONFIG"] = str(cfg_path)
    env["PYTHONPATH"] = str(SRC_PATH) + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "show"],
        env=env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert proc.returncode == 1
    assert "error[CONFIG_UNKNOWN_KEY]:" in proc.stderr
    assert "hint: Allowed:" in proc.stderr


def test_terminal_labels_default(tmp_path, monkeypatch):
    """Minimal config with only repo keeps package-default terminal labels."""
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    cfg = load_config()
    assert "issuesmith:merge-done" in cfg.terminal_labels
    assert "bump:done" in cfg.terminal_labels


_REVIEW_STEP = {
    "review": {
        "role": "design",
        "template": "t.md",
        "success_status": "ok",
        "failure_status": "fail",
    }
}


@pytest.mark.parametrize(
    "extra,path_fragment,expect_unknown",
    [
        ({"merge": {"state_wait_attempts": 1}}, "merge", True),
        ({"name": "workflow-name"}, "name", True),
        ({"scope_size": {"enabled": False}}, "scope_size.enabled", True),
        ({"scope_size": {"atomic_phrases": ["x"]}}, "scope_size.atomic_phrases", True),
        ({"scope_size": {"delete_with_new": True}}, "scope_size.delete_with_new", True),
        ({"scope_size": {"exclude_prefixes": ["tests/"]}}, "scope_size.exclude_prefixes", True),
        ({"scope_size": {"max_slices": 2}}, "scope_size.max_slices", True),
        ({"andon": {"causes": {"x": "unknown"}}}, "andon.causes", True),
        ({"andon": {"auto_rerun_max": 2}}, "andon.auto_rerun_max", True),
        (
            {
                "andon": {
                    "auto_answer": [
                        {
                            "name": "r",
                            "match": {"rule_id": "a", "kind": "decision"},
                            "action": "resume",
                        }
                    ]
                }
            },
            "kind",
            False,
        ),
        (
            {
                "andon": {
                    "auto_answer": [
                        {
                            "name": "r",
                            "match": {"rule_id": "a", "step": "cp2"},
                            "action": "resume",
                        }
                    ]
                }
            },
            "step",
            False,
        ),
        ({"concurrency": {"strict_order": True}}, "concurrency.strict_order", True),
        ({"derived_allow": {"enabled": False}}, "derived_allow.enabled", True),
        (
            {
                "engines": {
                    "design": {
                        "heavy": [["claude", "m"]],
                        "timeout_sec": 60,
                        "pause_ttl_sec": 10,
                    }
                }
            },
            "pause_ttl_sec",
            True,
        ),
        ({"milestone_chain": {"auto_close_parent": False}}, "auto_close_parent", True),
        ({"paths": {"brake_state": "jobs/x.json"}}, "paths.brake_state", True),
        (
            {"paths": {"diagnoses": "jobs/other.jsonl", "queue": "jobs/q.jsonl"}},
            "paths.diagnoses",
            True,
        ),
        ({"scope_coupling": {"data_file_tests": False}}, "data_file_tests", True),
        (
            {
                "steps": {
                    "cp2": {
                        "review": {**_REVIEW_STEP["review"], "tier": "light"},
                    }
                }
            },
            "steps.cp2.review.tier",
            True,
        ),
        ({"version": {"bump_command": ["echo", "bump"]}}, "version.bump_command", True),
        ({"version": {"policy": "command"}}, "version.policy", False),
    ],
)
def test_removed_keys_raise_unknown_key(
    monkeypatch, tmp_path, extra: dict, path_fragment: str, expect_unknown: bool
):
    """Refs #8473 — removed issuesmith.yaml keys raise ConfigError on load."""
    _write_config(tmp_path, monkeypatch, _base_payload(**extra))
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    if expect_unknown:
        assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"
    assert path_fragment in exc_info.value.message


def test_removed_concurrency_overlay_strict_order_raises(
    monkeypatch, tmp_path,
) -> None:
    """Refs #8473 — paths.concurrency overlay strict_order is rejected."""
    overlay_dir = tmp_path / "configs"
    overlay_dir.mkdir()
    (overlay_dir / "concurrency.yaml").write_text(
        "strict_order: true\n",
        encoding="utf-8",
    )
    _write_config(
        tmp_path,
        monkeypatch,
        _base_payload(
            paths={
                "concurrency": "configs/concurrency.yaml",
                "queue": "jobs/q.jsonl",
            }
        ),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"
    assert "strict_order" in exc_info.value.message
