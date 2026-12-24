"""`queue status --json` has no `halt` / `halt_reason`; `blocks` is the stop signal."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
os.environ.setdefault("ISSUESMITH_CONFIG", str(_REPO_ROOT / BUNDLED))

from issuesmith import queue as queue_mod  # noqa: E402
from issuesmith.config import load_config, reset_config_cache  # noqa: E402
from issuesmith.queue_store import QueueBlock, QueueStore  # noqa: E402

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def cfg(pytestconfig, tmp_path, monkeypatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    config = load_config(path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    monkeypatch.setattr(queue_mod, "get_config", lambda: config)

    def _no_forge(**_kwargs):
        raise RuntimeError("no forge in tests")

    monkeypatch.setattr(queue_mod, "get_forge", _no_forge)
    monkeypatch.setattr(queue_mod, "seed_window", lambda *a, **k: (None, None, 5))
    monkeypatch.setattr(
        queue_mod,
        "_issuesmith_latest_done_mtime",
        lambda: (NOW - timedelta(minutes=2)).timestamp(),
    )
    return config


@pytest.fixture
def store(tmp_path, cfg):
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    return QueueStore(
        queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock"
    )


def _paths(store):
    return {
        "queue_path": store.queue_path,
        "state_path": store.state_path,
        "lock_path": store.lock_path,
    }


def _block():
    return QueueBlock(
        scope="all", kind="manual", reason="maintenance", until=None, set_by="tester"
    )


def test_empty_store_has_no_halt_fields(cfg, store):
    payload = queue_mod.status_payload(**_paths(store), now=NOW)
    assert "halt" not in payload
    assert "halt_reason" not in payload
    assert payload["blocks"] == []


def test_active_block_has_no_halt_fields(cfg, store):
    store.add_block(_block())
    payload = queue_mod.status_payload(**_paths(store), now=NOW)
    assert "halt" not in payload
    assert "halt_reason" not in payload
    assert len(payload["blocks"]) == 1
    assert set(payload["blocks"][0]) == {"scope", "kind", "reason", "until", "set_by"}


def test_cmd_status_json_has_no_halt_fields(cfg, store, capsys):
    store.add_block(_block())
    args = argparse.Namespace(json=True)
    assert queue_mod._cmd_status(args, now=NOW) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert "halt" not in parsed
    assert "halt_reason" not in parsed
    assert len(parsed["blocks"]) == 1


def test_cmd_status_text_shows_block(cfg, store, capsys):
    store.add_block(_block())
    args = argparse.Namespace(json=False)
    assert queue_mod._cmd_status(args, now=NOW) == 0
    out = capsys.readouterr().out
    assert "  block scope=all kind=manual reason='maintenance' until=None set_by=tester" in out
    assert "blocks=1" in out
