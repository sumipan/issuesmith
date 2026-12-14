"""Tests for issuesmith.queue_triage deterministic_decision."""

from __future__ import annotations

import pytest

from tests import _queue_helpers as _helpers

nexus_config = _helpers.nexus_config

pytestmark = pytest.mark.usefixtures("nexus_config")

from tests._queue_helpers import _NOW, _VALID_BODY  # noqa: E402


class TestDeterministicDecision:
    def test_closed(self):
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 1, "draft", "s",
            "automation", "low", _NOW, ("bot",),
        )
        d = deterministic_decision(req, {"state": "CLOSED", "title": "x", "body": _VALID_BODY, "labels": []}, recorded=None)
        assert d.kind == "closed"
        assert d.close_issue is False

    def test_closed_force_without_done_keeps(self):
        """CLOSED + force without the requested phase's done label → keep (#2825 issue 2)."""
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 1, "merge", "recovery",
            "human", "high", _NOW, ("sumipan",),
        )
        d = deterministic_decision(
            req,
            {
                "state": "CLOSED",
                "title": "x",
                "body": _VALID_BODY,
                "labels": [{"name": "issuesmith:develop-done"}],
            }, recorded=None, force=True,
        )
        assert d.kind == "keep"


    def test_already_ready(self):
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 1, "draft", "s",
            "automation", "low", _NOW, ("bot",),
        )
        d = deterministic_decision(
            req,
            {
                "state": "OPEN",
                "title": "x",
                "body": _VALID_BODY,
                "labels": [{"name": "issuesmith:draft-ready"}],
            },
            recorded=None,
        )
        assert d.kind == "already_processed"
        assert d.comment is False

    def test_done_label_blocks_without_force(self):
        """Re-enqueue develop on a develop-done Issue is blocked without force (2026-09-04)."""
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 1, "develop", "recovery",
            "human", "high", _NOW, ("sumipan",),
        )
        d = deterministic_decision(
            req,
            {
                "state": "OPEN",
                "title": "x",
                "body": _VALID_BODY,
                "labels": [{"name": "issuesmith:develop-done"}],
            },
            recorded=None,
        )
        assert d.kind == "already_processed"


    def test_running_label_blocks_even_with_force(self):
        """force=True must not bypass -running (in progress) — keep #2813 double-enqueue protection."""
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 1, "develop", "recovery",
            "human", "high", _NOW, ("sumipan",),
        )
        d = deterministic_decision(
            req,
            {
                "state": "OPEN",
                "title": "x",
                "body": _VALID_BODY,
                "labels": [{"name": "issuesmith:develop-running"}],
            }, recorded=None, force=True,
        )
        assert d.kind == "already_processed"


    def test_newer_bump_title_does_not_close_request(self):
        """Refs #7329."""
        from issuesmith.queue_store import QueueRequest
        from issuesmith.queue_triage import deterministic_decision

        req = QueueRequest(
            "11111111-1111-1111-1111-111111111111", 10, "draft", "s",
            "automation", "low", _NOW, ("bot",),
        )
        d = deterministic_decision(
            req,
            {
                "state": "OPEN",
                "number": 10,
                "title": "app: bump dep to v0.1.0",
                "body": _VALID_BODY,
                "labels": [],
            },
            recorded=None,
        )
        assert d.kind == "keep"
        assert d.close_issue is False
