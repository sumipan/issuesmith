"""tests/tools/issuesmith/test_queue_migration.py — v1 state migration + seed idempotency."""
from __future__ import annotations

import json
from pathlib import Path

from issuesmith.queue_store import QueueStore

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "issuesmith"


class TestV1StateMigration:
    def test_v1_state_preserves_halt(self, tmp_path):
        v1 = {"cursor": 2, "last_issue": 999, "halt": True, "halt_reason": "stopped"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps(v1), encoding="utf-8")

        store = QueueStore(
            queue_path=tmp_path / "queue.jsonl",
            state_path=state_path,
            lock_path=tmp_path / "lock",
        )
        snap = store.snapshot()
        assert snap.halt is True
        assert snap.halt_reason == "stopped"
