from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import _REMOVED_ENV_VARS, ConfigError, load_config, reset_config_cache

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


def _clear_removed_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _REMOVED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _write_config(pytestconfig: pytest.Config, tmp_path: Path, **path_overrides: str) -> Path:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    queue_dir = tmp_path / "queue"
    paths: dict[str, str] = {
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    paths.update(path_overrides)
    data["paths"] = {**(data.get("paths") or {}), **paths}
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    return cfg_path


@pytest.mark.parametrize(
    "env_name, needle",
    [
        ("ISSUESMITH_QUEUE_DIR", "paths.queue"),
        ("METRICS_JSONL_PATH", "paths.metrics"),
        ("AGENT_SKILLS_DIR", "paths.agent_skills"),
    ],
)
def test_removed_path_env_raises_config_error(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    needle: str,
) -> None:
    cfg_path = _write_config(pytestconfig, tmp_path)
    _clear_removed_path_env(monkeypatch)
    monkeypatch.setenv(env_name, str(tmp_path / "env-value"))
    reset_config_cache()
    error = pytest.raises(ConfigError, load_config, cfg_path).value
    reset_config_cache()
    assert env_name in error.message and needle in error.message


def test_queue_store_for_config_uses_paths(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = _write_config(pytestconfig, tmp_path)
    _clear_removed_path_env(monkeypatch)
    reset_config_cache()
    cfg = load_config(cfg_path)
    from issuesmith.ops.labels import _queue_store_for_config

    store = _queue_store_for_config(cfg)
    reset_config_cache()
    assert store.queue_path == cfg.paths.queue
    assert store.state_path == cfg.paths.queue_state
    assert store.lock_path == cfg.paths.queue_lock


def test_metrics_recorder_uses_paths_metrics(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = _write_config(pytestconfig, tmp_path)
    _clear_removed_path_env(monkeypatch)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    from issuesmith.config import get_config
    from issuesmith.engine import _metrics_recorder
    from issuesmith.metrics_events import metrics_sink

    cfg = get_config()
    recorder = _metrics_recorder()
    reset_config_cache()
    assert recorder._output_path == metrics_sink(cfg.paths.metrics)


def test_agent_skills_default_expands_home(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = _write_config(pytestconfig, tmp_path)
    _clear_removed_path_env(monkeypatch)
    reset_config_cache()
    cfg = load_config(cfg_path)
    reset_config_cache()
    assert cfg.paths.agent_skills == Path("~/.agents/skills").expanduser().resolve()


def test_agent_skills_manifest_check_uses_config_path(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skills_root = tmp_path / "skills"
    manifest = skills_root / "broken" / "SKILL.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("no frontmatter here\n", encoding="utf-8")
    cfg_path = _write_config(pytestconfig, tmp_path, agent_skills=str(skills_root))
    _clear_removed_path_env(monkeypatch)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    from issuesmith.ops.preflight import _check_agent_skill_manifests

    ok, message = _check_agent_skill_manifests()
    reset_config_cache()
    assert ok is False
    assert str(manifest) in message


def test_load_config_accepts_paths_agent_skills(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "my-skills"
    cfg_path = _write_config(pytestconfig, tmp_path, agent_skills=str(custom))
    _clear_removed_path_env(monkeypatch)
    reset_config_cache()
    cfg = load_config(cfg_path)
    reset_config_cache()
    assert cfg.paths.agent_skills == custom.resolve()

REMOVED_TUNING_ENV = [
    "ISSUESMITH_ENGINE_WAIT_POLL_SEC",
    "ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC",
    "ISSUESMITH_ENGINE_WAIT_MAX_SEC",
    "ISSUESMITH_FETCH_LOCK_WAIT",
    "ISSUESMITH_FETCH_TIMEOUT_SEC",
    "ISSUESMITH_PYTEST_TIMEOUT_SEC",
]


def _assert_defaults() -> None:
    from issuesmith import engine, target_checks, worktree
    from issuesmith.gates import command

    assert engine._wait_poll_sec() == 60
    assert engine._wait_max_sec() == 21600
    assert worktree._lock_wait_seconds() == 30
    assert worktree._fetch_timeout_sec() == 300
    assert target_checks._setup_command_timeout_sec() == 1500
    assert command._command_timeout_sec() == 1500


@pytest.mark.parametrize("env_name", REMOVED_TUNING_ENV)
def test_removed_tuning_env_raises_config_error(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    cfg_path = _write_config(pytestconfig, tmp_path)
    _clear_removed_path_env(monkeypatch)
    monkeypatch.setenv(env_name, "5")
    reset_config_cache()
    error = pytest.raises(ConfigError, load_config, cfg_path).value
    reset_config_cache()
    assert env_name in error.message and "no longer read" in error.message


def test_tuning_defaults_with_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_removed_path_env(monkeypatch)
    _assert_defaults()


def test_tuning_env_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_removed_path_env(monkeypatch)
    monkeypatch.setenv("ISSUESMITH_ENGINE_WAIT_POLL_SEC", "5")
    monkeypatch.setenv("ISSUESMITH_PYTEST_TIMEOUT_SEC", "7")
    _assert_defaults()
