"""Manual-mode parents waiting for split in queue status and doctor."""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
os.environ.setdefault("ISSUESMITH_CONFIG", str(_REPO_ROOT / BUNDLED))

from issuesmith.config import load_config, reset_config_cache
from issuesmith.queue import _queue_doctor_payload, status_payload, waiting_split_issues
from issuesmith.queue_store import QueueStore


def _issue(num: int, labels: list[str]) -> dict:
    return {
        "number": num,
        "labels": [{"name": x} for x in labels],
        "state": "open",
    }


@pytest.fixture
def manual_cfg(pytestconfig, tmp_path, monkeypatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["milestone_chain"] = {"mode": "manual"}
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

    def _get():
        return cfg

    import issuesmith.config as config_mod
    import issuesmith.milestone as milestone_mod
    import issuesmith.queue as queue_mod

    monkeypatch.setattr(config_mod, "get_config", _get)
    monkeypatch.setattr(milestone_mod, "get_config", _get)
    monkeypatch.setattr(queue_mod, "get_config", _get)
    monkeypatch.setattr("issuesmith.queue.get_forge", lambda **k: SimpleNamespace())
    return cfg


@pytest.fixture
def store(tmp_path, manual_cfg):
    q = tmp_path / "queue.jsonl"
    s = tmp_path / "state.json"
    lock = tmp_path / "queue.lock"
    q.write_text("", encoding="utf-8")
    return QueueStore(queue_path=q, state_path=s, lock_path=lock)


@pytest.fixture
def ready_parent(manual_cfg, monkeypatch):
    issue = _issue(42, ["issuesmith:design-done", "scope:milestone"])
    monkeypatch.setattr(
        "issuesmith.queue._list_scope_milestone_parents",
        lambda _client: [issue],
    )
    return issue


def _store_paths(store: QueueStore) -> dict[str, object]:
    return {
        "queue_path": store.queue_path,
        "state_path": store.state_path,
        "lock_path": store.lock_path,
    }


def test_waiting_split_in_status_and_doctor(manual_cfg, store, ready_parent):
    snap = store.snapshot()
    client = SimpleNamespace()
    assert waiting_split_issues(client, snap, manual_cfg) == [42]
    payload = status_payload(**_store_paths(store))
    assert payload["waiting_split"] == [42]
    args = argparse.Namespace()
    code, doc = _queue_doctor_payload(args)
    assert doc["waiting_split_issues"] == [42]
    assert doc["ok"] is True
    assert code == 0


def test_waiting_split_excludes_split_ready_label(manual_cfg, store, monkeypatch):
    issue = _issue(42, ["issuesmith:design-done", "scope:milestone", "issuesmith:split-ready"])
    monkeypatch.setattr("issuesmith.queue._list_scope_milestone_parents", lambda _c: [issue])
    snap = store.snapshot()
    assert waiting_split_issues(SimpleNamespace(), snap, manual_cfg) == []


def test_waiting_split_excludes_active_request(manual_cfg, store, ready_parent):
    store.enqueue(
        issue=42,
        phase="split",
        source="test",
        actor_kind="human",
        priority="normal",
        requested_by=["test"],
        requested_at=datetime.now(timezone.utc).isoformat(),
    )
    snap = store.snapshot()
    assert waiting_split_issues(SimpleNamespace(), snap, manual_cfg) == []


def test_waiting_split_excludes_in_flight(manual_cfg, store, ready_parent):
    store.add_in_flight(42, engine="cursor", role="implementation")
    snap = store.snapshot()
    assert waiting_split_issues(SimpleNamespace(), snap, manual_cfg) == []


def test_waiting_split_excludes_milestone_chain(manual_cfg, store, ready_parent):
    store.update_milestone_chain(42, {"stage": "children"})
    snap = store.snapshot()
    assert waiting_split_issues(SimpleNamespace(), snap, manual_cfg) == []


def test_waiting_split_empty_in_auto_mode(pytestconfig, tmp_path, monkeypatch, store):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["milestone_chain"] = {"enabled": True, "mode": "auto"}
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    cfg = load_config(path)

    def _get():
        return cfg

    monkeypatch.setattr("issuesmith.queue.get_config", _get)
    monkeypatch.setattr("issuesmith.queue.get_forge", lambda **k: SimpleNamespace())
    monkeypatch.setattr(
        "issuesmith.queue._list_scope_milestone_parents",
        lambda _c: [_issue(42, ["issuesmith:design-done", "scope:milestone"])],
    )
    snap = store.snapshot()
    assert waiting_split_issues(SimpleNamespace(), snap, cfg) == []