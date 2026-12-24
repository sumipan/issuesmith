from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from issuesmith import engine
from issuesmith.config import get_config, reset_config_cache

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture
def config_root(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    queue_dir = tmp_path / "queue"
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "quota_state": str(tmp_path / "quota-gate.json"),
        "engine_state": str(tmp_path / "state" / "engine.yml"),
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH", "AGENT_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield tmp_path
    reset_config_cache()


def test_defaults_without_state_files(
    config_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert engine.main(["show", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state_source"] == "default"
    assert out["roles"]
    for item in out["roles"]:
        expected_engine, expected_model = get_config().engines[item["role"]].heavy[0]
        assert item["engine"] == expected_engine
        assert item["model"] == expected_model


def test_old_state_file_is_rejected(
    config_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (config_root / ".issuesmith-engine").write_text("sonnet\n")
    assert engine.main(["show"]) != 0
    err = capsys.readouterr().err
    assert "error[CONFIG_ERROR]" in err
    assert ".issuesmith-engine" in err
    assert "engine switch" in err


def test_bare_word_state_file_is_rejected(
    config_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = config_root / "state" / "engine.yml"
    state.parent.mkdir()
    state.write_text("sonnet\n")
    assert engine.main(["show"]) != 0
    assert "engine state must be a mapping" in capsys.readouterr().err
