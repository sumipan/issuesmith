"""Queue dispatch aborts when label projection fails (#10171)."""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith.queue import PlanEntry, QueuePlan, apply
from issuesmith.queue_triage import comment_marker
from tests._queue_helpers import _NOW, _store

NS = "issuesmith"


class _DispatchForge:
    def __init__(
        self,
        issues: dict[int, dict],
        *,
        fail_updates_for: set[int] | None = None,
    ) -> None:
        self.issues = issues
        self.fail_updates_for = fail_updates_for or set()
        self.updates: list[tuple[int, dict]] = []
        self.comments: list[tuple[int, str]] = []

    def issue_get(self, number: int, fields=None) -> dict:
        data = dict(self.issues[number])
        data.setdefault("number", number)
        return data

    def issue_update(self, number: int, **kwargs) -> None:
        if number in self.fail_updates_for:
            raise RuntimeError("boom")
        self.updates.append((number, kwargs))
        labels = {
            lb["name"] if isinstance(lb, dict) else str(lb)
            for lb in self.issues[number].get("labels", [])
        }
        labels |= set(kwargs.get("labels_add") or [])
        labels -= set(kwargs.get("labels_remove") or [])
        self.issues[number]["labels"] = [{"name": lb} for lb in sorted(labels)]

    def get_issue_comments(self, number: int) -> list:
        return []

    def issue_comment(self, number: int, body: str) -> None:
        self.comments.append((number, body))


def _issue_payload(number: int, labels: list[str] | None = None) -> dict:
    return {
        "number": number,
        "state": "open",
        "title": "t",
        "body": "b",
        "labels": [{"name": lb} for lb in (labels or [])],
    }


def _dispatch_entry(request_id: str, issue: int, *, phase: str = "develop") -> PlanEntry:
    return PlanEntry(
        request_id=request_id,
        issue=issue,
        phase=phase,
        engine="claude",
        decision="dispatch",
        reason="ok",
        detail="",
    )


def _patch_dispatch_helpers(monkeypatch) -> None:
    monkeypatch.setattr("issuesmith.queue._handler_key_consumed", lambda *a, **k: False)


def test_apply_skips_failed_entry_and_dispatches_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10171 — one failed label update must not block later dispatch entries."""
    store = _store(tmp_path)
    first = store.enqueue(
        issue=201,
        phase="develop",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["t"],
        requested_at=_NOW,
    ).request_id
    second = store.enqueue(
        issue=202,
        phase="develop",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["t"],
        requested_at=_NOW,
    ).request_id
    store.set_issue_phases(201, {"draft": "done"})
    store.set_issue_phases(202, {"draft": "done"})
    client = _DispatchForge(
        {
            201: _issue_payload(201, [f"{NS}:draft-done"]),
            202: _issue_payload(202, [f"{NS}:draft-done"]),
        },
        fail_updates_for={201},
    )
    _patch_dispatch_helpers(monkeypatch)
    revision = store.snapshot().revision
    started = apply(
        store,
        client,
        QueuePlan(
            revision=revision,
            entries=(_dispatch_entry(first, 201), _dispatch_entry(second, 202)),
            halt=False,
        ),
    )
    snap = store.snapshot()
    assert len(started) == 1
    assert started[0].request_id == second
    assert started[0].issue == 202
    assert first in snap.active_order
    assert second not in snap.active_order
    assert not any(row.get("issue") == 201 for row in snap.in_flight)
    assert any(row.get("issue") == 202 for row in snap.in_flight)
    assert first not in snap.completed_request_ids
    assert second in snap.completed_request_ids
    assert not any(
        comment_marker(first, "dispatched") in body for _n, body in client.comments
    )
    assert any(
        comment_marker(second, "dispatched") in body for _n, body in client.comments
    )


def test_apply_records_label_projection_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10171 — failed projection stores diagnostic meta on the request."""
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=301,
        phase="develop",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["t"],
        requested_at=_NOW,
    ).request_id
    store.set_issue_phases(301, {"draft": "done"})
    client = _DispatchForge(
        {301: _issue_payload(301, [f"{NS}:draft-done"])},
        fail_updates_for={301},
    )
    _patch_dispatch_helpers(monkeypatch)
    revision = store.snapshot().revision
    apply(
        store,
        client,
        QueuePlan(
            revision=revision,
            entries=(_dispatch_entry(rid, 301),),
            halt=False,
        ),
    )
    err = store.snapshot().request_meta[rid]["label_projection_error"]
    assert err["issue"] == 301
    assert "boom" in err["message"]


def test_failed_dispatch_retries_on_next_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10171 — a failed dispatch retries until label projection succeeds."""
    store = _store(tmp_path)
    rid = store.enqueue(
        issue=401,
        phase="develop",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["t"],
        requested_at=_NOW,
    ).request_id
    store.set_issue_phases(401, {"draft": "done"})
    client = _DispatchForge(
        {401: _issue_payload(401, [f"{NS}:draft-done"])},
        fail_updates_for={401},
    )
    _patch_dispatch_helpers(monkeypatch)
    revision = store.snapshot().revision
    plan = QueuePlan(
        revision=revision,
        entries=(_dispatch_entry(rid, 401),),
        halt=False,
    )
    assert apply(store, client, plan) == []
    assert rid in store.snapshot().active_order
    client.fail_updates_for.clear()
    started = apply(store, client, plan)
    assert len(started) == 1
    assert started[0].request_id == rid
    assert rid in store.snapshot().completed_request_ids
    assert any(row.get("issue") == 401 for row in store.snapshot().in_flight)
