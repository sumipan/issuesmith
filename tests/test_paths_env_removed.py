from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, load_config, reset_config_cache

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


def _clear_removed_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH", "AGENT_SKILLS_DIR"):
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