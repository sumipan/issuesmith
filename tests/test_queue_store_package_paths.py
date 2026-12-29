"""QueueStore refuses config-default queue paths inside the installed package."""
from __future__ import annotations

import uuid

import pytest
import yaml

from issuesmith import queue_store
from issuesmith.config import ConfigError, reset_config_cache

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


def _package_config(pytestconfig, tmp_path, monkeypatch):
    probe = queue_store._PACKAGE_DIR / f"_queue_path_probe_{uuid.uuid4().hex}"
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    paths = data.setdefault("paths", {})
    paths["queue"] = str(probe / "queue.jsonl")
    paths["queue_state"] = str(probe / "state.json")
    paths["queue_lock"] = str(probe / "queue.lock")
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    return probe


def test_in_package_defaults_refuse_locks(pytestconfig, tmp_path, monkeypatch):
    probe = _package_config(pytestconfig, tmp_path, monkeypatch)
    store = queue_store.QueueStore()
    for make in (store.lock, store.dispatch_lock, lambda: store.andon_answer_lock(1)):
        with pytest.raises(ConfigError) as exc:
            with make():
                pass
        assert exc.value.code == "CONFIG_ERROR"
        assert "ISSUESMITH_CONFIG" in str(exc.value.hint)
    assert not probe.exists()


def test_outside_defaults_lock(tmp_config, tmp_path):
    store = queue_store.QueueStore()
    with store.lock():
        pass
    assert store.lock_path.exists()
    assert tmp_path in store.lock_path.parents


def test_explicit_paths_are_not_checked(pytestconfig, tmp_path, monkeypatch):
    probe = _package_config(pytestconfig, tmp_path, monkeypatch)
    store = queue_store.QueueStore(
        queue_path=tmp_path / "q" / "queue.jsonl",
        state_path=tmp_path / "q" / "state.json",
        lock_path=tmp_path / "q" / "queue.lock",
    )
    with store.lock():
        pass
    with store.dispatch_lock():
        pass
    assert (tmp_path / "q" / "queue.lock").exists()
    assert not probe.exists()


def test_andon_list_reports_config_error(pytestconfig, tmp_path, monkeypatch, capsys):
    import ghdag.forge

    from issuesmith import cli

    probe = _package_config(pytestconfig, tmp_path, monkeypatch)

    class _Client:
        def list_issues(self, *a, **k):
            return []

        def __getattr__(self, name):
            return lambda *a, **k: []

    monkeypatch.setattr(ghdag.forge, "get_forge", lambda *a, **k: _Client())
    with pytest.raises(SystemExit) as exc:
        cli.main(["andon", "list"])
    assert exc.value.code != 0
    assert "CONFIG_ERROR" in capsys.readouterr().err
    assert not probe.exists()
