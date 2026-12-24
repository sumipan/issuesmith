"""`queue status` shows the recorded wait reason of each active request."""

from __future__ import annotations

import argparse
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
from issuesmith.queue_store import QueueStore  # noqa: E402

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


def _enqueue(store, issue):
    result = store.enqueue(
        issue=issue,
        phase="develop",
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["test"],
        requested_at=NOW.isoformat(),
    )
    return result.request_id


def _paths(store):
    return {
        "queue_path": store.queue_path,
        "state_path": store.state_path,
        "lock_path": store.lock_path,
    }


def _line(store, capsys, issue):
    args = argparse.Namespace(json=False)
    assert queue_mod._cmd_status(args, now=NOW) == 0
    out = capsys.readouterr().out
    lines = [x for x in out.splitlines() if f"issue=#{issue} phase=" in x]
    assert len(lines) == 1
    return lines[0]


def test_pipeline_not_idle_shows_minutes_left(cfg, store, capsys):
    rid = _enqueue(store, 42)
    store.record_wait_reasons({rid: (42, "pipeline_not_idle")}, NOW)
    assert "wait=waiting for line to settle (3 min left)" in _line(store, capsys, 42)


def test_no_reason_leaves_line_unchanged(cfg, store, capsys):
    _enqueue(store, 43)
    line = _line(store, capsys, 43)
    assert line.endswith("source=manual")
    assert "wait=" not in line


def test_slot_full_has_no_minutes(cfg, store, capsys):
    rid = _enqueue(store, 44)
    store.record_wait_reasons({rid: (44, "slot_full")}, NOW)
    line = _line(store, capsys, 44)
    assert "wait=slot not free" in line
    assert "min left" not in line


def test_status_payload_wait_reasons(cfg, store):
    rid = _enqueue(store, 42)
    store.record_wait_reasons({rid: (42, "pipeline_not_idle")}, NOW)
    payload = queue_mod.status_payload(**_paths(store), now=NOW)
    for key in (
        "revision", "active", "blocks", "in_flight",
        "stopped", "plan", "waiting_deps", "waiting_split", "halted_chains",
    ):
        assert key in payload
    first = payload["wait_reasons"][0]
    assert first["request_id"] == rid
    assert first["issue"] == 42
    assert first["wait_reason"] == "pipeline_not_idle"
    assert first["idle_remaining_minutes"] == 3


def test_idle_remaining_minutes():
    assert queue_mod._idle_remaining_minutes(5, None, NOW) is None
    done = (NOW - timedelta(minutes=10)).timestamp()
    assert queue_mod._idle_remaining_minutes(5, done, NOW) == 0
