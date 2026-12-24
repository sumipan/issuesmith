"""Legacy halt keys in the queue state file are rejected and migrated by `queue migrate`."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
os.environ.setdefault("ISSUESMITH_CONFIG", str(_REPO_ROOT / BUNDLED))

from issuesmith import queue as queue_mod  # noqa: E402
from issuesmith.queue_store import (  # noqa: E402
    LEGACY_HALT_KEYS,
    QueueBlock,
    QueueStateLegacyError,
    QueueStore,
)


@pytest.fixture
def store(tmp_path):
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    return QueueStore(queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock")


def _argv(store, *rest):
    return [
        "--queue-path",
        str(store.queue_path),
        "--state-path",
        str(store.state_path),
        "--lock-path",
        str(store.lock_path),
        *rest,
    ]


def _write(store, data):
    store.state_path.write_text(json.dumps(data), encoding="utf-8")


def test_block_round_trip_current_shape(store):
    store.add_block(QueueBlock(scope="all", kind="manual", reason="x", until=None, set_by="t"))
    snap = store.snapshot()
    assert [b.kind for b in snap.blocks] == ["manual"]
    saved = json.loads(store.state_path.read_text())
    assert not any(k in saved for k in LEGACY_HALT_KEYS)


def test_snapshot_raises_on_legacy_keys(store):
    _write(store, {"halt": True, "halt_reason": "r1"})
    with pytest.raises(QueueStateLegacyError) as ei:
        store.snapshot()
    err = ei.value
    assert err.code == "CONFIG_ERROR"
    assert str(store.state_path) in err.message
    assert "halt, halt_reason" in err.message
    assert err.hint == "issuesmith queue migrate"


def test_migrate_dry_run_leaves_file(store, capsys):
    _write(store, {"halt": True, "halt_reason": "r1"})
    before = store.state_path.read_bytes()
    assert queue_mod.main(_argv(store, "migrate", "--dry-run")) == 0
    out = capsys.readouterr().out
    assert '"reason": "r1"' in out and '"scope": "all"' in out and '"kind": "legacy"' in out
    assert store.state_path.read_bytes() == before


def test_migrate_writes_block(store):
    _write(
        store,
        {
            "halt": True,
            "halt_scope": "repo:o/r",
            "halt_event": "budget",
            "halt_reason": "r1",
        },
    )
    assert queue_mod.main(_argv(store, "migrate")) == 0
    saved = json.loads(store.state_path.read_text())
    assert not any(k in saved for k in LEGACY_HALT_KEYS)
    expected = {
        "scope": "repo:o/r",
        "kind": "budget",
        "reason": "r1",
        "until": None,
        "set_by": "migrate",
    }
    assert saved["blocks"] == [expected]
    snap = store.snapshot()
    assert [(b.scope, b.kind, b.reason) for b in snap.blocks] == [("repo:o/r", "budget", "r1")]


def test_migrate_current_shape_noop(store, capsys):
    store.add_block(QueueBlock(scope="all", kind="manual", reason="x", until=None, set_by="t"))
    before = store.state_path.read_bytes()
    assert queue_mod.main(_argv(store, "migrate")) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert store.state_path.read_bytes() == before


def test_migrate_halt_false_only_removes_keys(store):
    _write(store, {"halt": False, "halt_reason": None, "halt_scope": "all", "halt_event": None})
    assert queue_mod.main(_argv(store, "migrate")) == 0
    saved = json.loads(store.state_path.read_text())
    assert not any(k in saved for k in LEGACY_HALT_KEYS)
    assert saved["blocks"] == []
