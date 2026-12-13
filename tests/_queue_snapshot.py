"""Test helpers for queue snapshots without loading config at import time."""

from __future__ import annotations

from pathlib import Path


def empty_queue_snapshot(tmp_path: Path):
    from issuesmith.queue_store import QueueStore

    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    ).snapshot()