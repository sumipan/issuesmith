"""Legacy halt keys in the queue state file are rejected with a fix instruction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"

from issuesmith.config import reset_config_cache  # noqa: E402
from issuesmith.queue_store import (  # noqa: E402
    LEGACY_HALT_KEYS,
    QueueBlock,
    QueueStateLegacyError,
    QueueStore,
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    data = yaml.safe_load((_REPO_ROOT / BUNDLED).read_text())
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    data.setdefault("paths", {}).update(
        {
            "queue": str(q),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield QueueStore(queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock")
    reset_config_cache()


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
    for key in LEGACY_HALT_KEYS:
        assert key in err.hint
    assert "blocks" in err.hint
    assert "queue migrate" not in err.hint
