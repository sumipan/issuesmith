"""queue doctor: forge failures must not print ``doctor ok``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from issuesmith import queue as queue_mod
from issuesmith.config import load_config, reset_config_cache

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"

KEYS = {
    "ok",
    "orphan_active_order_ids",
    "untracked_running_issues",
    "stale_in_flight_issues",
    "waiting_split_issues",
    "halted_chain_parents",
}


@pytest.fixture
def cfg_env(tmp_path, monkeypatch):
    data = yaml.safe_load((_REPO_ROOT / BUNDLED).read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    cfg = load_config(path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    import issuesmith.config as config_mod
    import issuesmith.milestone as milestone_mod

    for mod in (config_mod, milestone_mod, queue_mod):
        monkeypatch.setattr(mod, "get_config", lambda: cfg)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_FORGE", "GHDAG_FORGE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_doctor_forge_unavailable_prints_error_and_hint_not_ok(cfg_env, monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_FORGE", "github")
    rc = queue_mod.main(["doctor"])
    out = capsys.readouterr()
    assert rc == 1
    assert "doctor ok" not in out.out
    assert "error[" in out.err
    assert "hint:" in out.err
    assert ".ghdag/config.yml" in out.err
    assert "forge_root" in out.err
    assert "forge: local" in out.err


def test_doctor_json_keys_unchanged_when_forge_unavailable(cfg_env, monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_FORGE", "github")
    rc = queue_mod.main(["doctor", "--json"])
    out = capsys.readouterr()
    assert rc == 1
    payload = json.loads(out.out.strip().splitlines()[-1])
    assert set(payload) == KEYS
    assert payload["ok"] is False


def test_doctor_ok_with_local_forge(cfg_env, monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(cfg_env / "forge"))
    assert queue_mod.main(["doctor"]) == 0
    assert "doctor ok" in capsys.readouterr().out
    assert queue_mod.main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert set(payload) == KEYS
    assert payload["ok"] is True
