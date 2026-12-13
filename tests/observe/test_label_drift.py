"""Label drift uses queue phase record vs GitHub labels (#9446)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from issuesmith.config import get_config
from issuesmith.observe import _detect_label_drift
from issuesmith.queue_store import QueueStore

_NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc).isoformat()


def test_label_drift_from_recorded_progress(tmp_path: Path) -> None:
    """Refs #9446."""
    cfg = get_config()
    ns = cfg.label_namespace
    store = QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )
    store.set_issue_phases(7, {"draft": "done"})
    store.add_in_flight(7, "cursor", phase="develop")
    snap = store.snapshot()

    class Client:
        def issue_get(self, number, fields=None):
            return {
                "number": number,
                "state": "OPEN",
                "labels": [{"name": f"{ns}:develop-running"}],
            }

    events = _detect_label_drift(snap, Client(), cfg, 8)
    drift = [e for e in events if e.issue == 7]
    assert len(drift) == 1
    assert drift[0].add == (f"{ns}:draft-done",)
    assert drift[0].remove == (f"{ns}:develop-running",)
