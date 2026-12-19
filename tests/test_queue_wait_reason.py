"""Queue wait reasons for waiting_deps parking."""

from __future__ import annotations

import json
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

pytest_plugins = ("tests.test_queue_phase_chain",)

from issuesmith import queue as qmod  # noqa: E402
from tests._queue_helpers import _NOW, _store  # noqa: E402
from tests.test_queue_phase_chain import _patch_paths  # noqa: E402
from tests.test_queue_waiting_deps import (  # noqa: E402
    _deps_body,
    _TrackingClient,
)

_FIXED_NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
_JST = ZoneInfo("Asia/Tokyo")


def _wait_reason_rows(queue_path: Path) -> list[dict]:
    rows: list[dict] = []
    if not queue_path.exists():
        return rows
    for line in queue_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        if data.get("event") == "queue_wait_reason":
            rows.append(data)
    return rows


def _park_issue_10_waiting_on_99(tmp_path, monkeypatch, issuesmith_config):
    _patch_paths(tmp_path, monkeypatch, issuesmith_config)
    store = _store(tmp_path)
    body = _deps_body(99)
    client = _TrackingClient(
        {
            10: {"state": "OPEN", "title": "t", "body": body, "labels": []},
            99: {"state": "OPEN", "title": "dep", "labels": []},
        }
    )
    rid = store.enqueue(
        issue=10,
        phase="draft",
        source="skill",
        actor_kind="human",
        priority="high",
        requested_by=["alice"],
        requested_at=_NOW,
    ).request_id
    qmod._sync_waiting_deps(store, client, now=_FIXED_NOW)
    return store, client, rid


def test_park_records_waiting_deps_reason(tmp_path, monkeypatch, issuesmith_config):
    """Refs #10392 AC1."""
    store, _client, rid = _park_issue_10_waiting_on_99(
        tmp_path, monkeypatch, issuesmith_config
    )
    rows = _wait_reason_rows(store.queue_path)
    matching = [r for r in rows if r.get("request_id") == rid]
    assert len(matching) == 1
    row = matching[0]
    assert row["issue"] == 10
    assert row["reason"] == "waiting_deps"
    assert row["event"] == "queue_wait_reason"


def test_restore_ends_waiting_deps_reason(tmp_path, monkeypatch, issuesmith_config):
    """Refs #10392 AC2."""
    store, client, rid = _park_issue_10_waiting_on_99(
        tmp_path, monkeypatch, issuesmith_config
    )
    client.issues[99]["state"] = "CLOSED"
    qmod._sync_waiting_deps(store, client, now=_FIXED_NOW)
    rows = [r for r in _wait_reason_rows(store.queue_path) if r.get("request_id") == rid]
    assert rows[-1]["reason"] is None


def test_dequeue_parked_request_ends_wait_reason(tmp_path, monkeypatch, issuesmith_config):
    """Refs #10392 AC3."""
    store, client, rid = _park_issue_10_waiting_on_99(
        tmp_path, monkeypatch, issuesmith_config
    )
    monkeypatch.setattr(qmod, "get_forge", lambda repo=None: client)
    args = Namespace(
        queue_path=None,
        state_path=None,
        lock_path=None,
        request_id=rid,
        reason="manual",
    )
    monkeypatch.setattr(qmod, "QueueStore", lambda **kw: store)
    rc = qmod._cmd_dequeue(args)
    assert rc == 0
    rows = [r for r in _wait_reason_rows(store.queue_path) if r.get("request_id") == rid]
    assert rows[-1]["reason"] is None
