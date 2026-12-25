"""A broken queue state file raises QueueStateBrokenError and is never rewritten."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"

from issuesmith.config import reset_config_cache  # noqa: E402
from issuesmith.config import ConfigError  # noqa: E402
from issuesmith.queue_store import (  # noqa: E402
    QueueBlock,
    QueueStateBrokenError,
    QueueStore,
    default_state,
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
    yield QueueStore(
        queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock"
    )
    reset_config_cache()


BROKEN = [
    b'{"blocks": [{"scope": "all"',
    b"[]",
    b"\xff\xfe",
]


@pytest.mark.parametrize("content", BROKEN)
def test_snapshot_raises(store, content):
    store.state_path.write_bytes(content)
    with pytest.raises(QueueStateBrokenError) as ei:
        store.snapshot()
    err = ei.value
    assert isinstance(err, ConfigError)
    assert err.code == "CONFIG_ERROR"
    assert str(store.state_path) in err.message
    assert err.hint
    assert "issuesmith.yaml" not in err.hint


@pytest.mark.parametrize("content", BROKEN)
def test_add_block_raises_and_keeps_bytes(store, content):
    store.state_path.write_bytes(content)
    before = store.state_path.read_bytes()
    block = QueueBlock(
        scope="all",
        kind="manual",
        reason="test",
        until=None,
        set_by="test",
    )
    with pytest.raises(QueueStateBrokenError):
        store.add_block(block)
    assert store.state_path.read_bytes() == before


def test_missing_state_file_is_default(store):
    assert not store.state_path.exists()
    assert store._load_state_unlocked() == default_state()
    assert store.snapshot().blocks == ()
