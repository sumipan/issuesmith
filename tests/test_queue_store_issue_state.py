"""Queue store issue phase records drive label projection (#9445)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from issuesmith.ops.labels import project_issue
from issuesmith.queue import PlanEntry, _apply_plan_dispatch, apply_redispatch_labels
from issuesmith.queue_store import QueueStore

NS = "issuesmith"


class _Forge:
    def __init__(self, labels: set[str] | list[str]) -> None:
        self.labels = set(labels)
        self.updates: list[dict] = []

    def issue_get(self, number: int, fields=None) -> dict:
        return {"number": number, "labels": [{"name": lb} for lb in sorted(self.labels)]}

    def issue_update(self, number: int, **kwargs) -> None:
        self.updates.append(kwargs)
        self.labels |= set(kwargs.get("labels_add") or [])
        self.labels -= set(kwargs.get("labels_remove") or [])


@pytest.fixture
def queue_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    qdir = tmp_path / "queue"
    qdir.mkdir()
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(qdir))
    return qdir


def test_project_issue_done_updates_record_and_labels(queue_dir: Path) -> None:
    """Refs #9445 — done phase is stored and projected to labels."""
    forge = _Forge([])
    store = QueueStore()
    project_issue(
        forge,
        9,
        lambda st: replace(st, phases={**st.phases, "draft": "done"}),
    )
    assert store.issue_phases(9) == {"draft": "done"}
    assert forge.updates
    assert forge.updates[-1]["labels_add"] == [f"{NS}:draft-done"]


def test_project_issue_realigns_labels_from_record(queue_dir: Path) -> None:
    """Refs #9445 — external label drift is corrected from the stored record."""
    forge = _Forge([f"{NS}:develop-running"])
    store = QueueStore()
    store.set_issue_phases(9, {"draft": "done"})
    project_issue(forge, 9, lambda st: st)
    assert forge.updates[-1]["labels_add"] == [f"{NS}:draft-done"]
    assert forge.updates[-1]["labels_remove"] == [f"{NS}:develop-running"]


def test_project_issue_seeds_record_without_label_write(queue_dir: Path) -> None:
    """Refs #9445 — first call seeds phase record from labels when none exists."""
    forge = _Forge([f"{NS}:draft-done"])
    store = QueueStore()
    project_issue(forge, 9, lambda st: st)
    assert store.issue_phases(9) == {"draft": "done"}
    assert forge.updates == []


def test_plan_dispatch_sets_ready_in_record(queue_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs #9445 — queue dispatch records ready on the issue phase axis."""
    store = QueueStore()
    rid = store.enqueue(
        issue=11,
        phase="draft",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_at="2026-01-01T00:00:00+09:00",
        requested_by=["tester"],
    ).request_id
    forge = MagicMock()
    forge.issue_get.return_value = {
        "number": 11,
        "state": "open",
        "labels": [],
        "title": "t",
        "body": "b",
    }
    entry = PlanEntry(
        request_id=rid,
        issue=11,
        phase="draft",
        engine="claude",
        decision="dispatch",
        reason="normal",
        detail="",
    )
    monkeypatch.setattr("issuesmith.queue._handler_key_consumed", lambda *a, **k: False)
    monkeypatch.setattr("issuesmith.queue._ensure_comment", lambda *a, **k: None)
    _apply_plan_dispatch(store, forge, entry)
    assert store.issue_phases(11) == {"draft": "ready"}


def test_legacy_state_without_issue_phases_key(queue_dir: Path) -> None:
    """Refs #9445 — old queue state files without issue_phases remain readable."""
    state_path = queue_dir / "issuesmith-queue-state.json"
    state_path.write_text(
        json.dumps({"schema_version": 1, "revision": 3, "active_order": []}) + "\n",
        encoding="utf-8",
    )
    store = QueueStore()
    assert store.issue_phases(42) is None
    store.snapshot()


def test_apply_redispatch_clears_phase_from_record(queue_dir: Path) -> None:
    """Refs #9445 — redispatch drops the target phase from stored progress."""
    forge = _Forge([f"{NS}:draft-done", f"{NS}:develop-running"])
    store = QueueStore()
    store.set_issue_phases(15, {"draft": "done", "develop": "running"})
    apply_redispatch_labels(
        forge, 15, "develop", {f"{NS}:draft-done", f"{NS}:develop-running"}
    )
    assert store.issue_phases(15) == {"draft": "done"}
