"""Andon readers and callers believe marked comments only from trusted authors."""

from __future__ import annotations

import logging

import pytest

from issuesmith import andon as andon_mod
from issuesmith.andon import (
    AndonRecord,
    answer,
    answer_if_open,
    apply_auto_answers,
    list_open,
    list_open_records,
    note,
    open_andon_kinds,
    plan_auto_answers,
    premise_confirmed,
    to_comment,
    trusted_andon_comments,
    write_closed_andons,
)
from issuesmith.comment_trust import CommentTrustUnavailableError

ISSUE = 7
ANDON_ID = f"issuesmith:{ISSUE}:review:0"
TOKEN = "bot"


class _HttpError(Exception):
    status_code = 404


class Client:
    """A non-local client at the forge boundary."""

    repo = "o/r"

    def __init__(self, andon=None, *, permissions=None, unreadable=False):
        self.permissions = permissions or {}
        self.unreadable = unreadable
        self.comments: list[dict] = []
        self.posted: list[str] = []
        self.labels_removed: list = []
        if andon is not None:
            self.add(TOKEN, to_comment(andon))

    def add(self, author, body):
        self.comments.append({"id": len(self.comments) + 1, "author": author, "body": body})

    def graphql(self, query, variables=None):
        if self.unreadable:
            raise RuntimeError("no viewer")
        return {"viewer": {"login": TOKEN}}

    def api_request(self, path, **kwargs):
        if self.unreadable:
            raise RuntimeError("no permission")
        login = path.split("/")[-2]
        if login not in self.permissions:
            raise _HttpError()
        return {"permission": self.permissions[login]}

    def list_issues(self, label=None, state=None):
        if label and label.startswith("issuesmith:andon-"):
            return [{"number": ISSUE, "body": ""}]
        return []

    def get_issue_comments(self, number):
        return list(self.comments)

    def issue_comment(self, number, body):
        self.posted.append(body)
        self.add(TOKEN, body)

    def issue_get(self, number, fields=None):
        return {"body": "", "state": "open"}

    def issue_update(self, number, **kwargs):
        self.labels_removed.append(kwargs)


def _andon(**kw):
    return AndonRecord(
        id=ANDON_ID,
        kind="decision",
        issue=ISSUE,
        step="review",
        rule_id="review.x",
        summary="s",
        **kw,
    )


@pytest.fixture(autouse=True)
def _quiet_side_effects(monkeypatch, tmp_path, tmp_config):
    monkeypatch.setattr(andon_mod, "project_issue", lambda *a, **k: ([], []))
    monkeypatch.setattr(andon_mod, "_call_resume_hook", lambda *a, **k: None)
    monkeypatch.setattr(andon_mod, "_default_metrics_path", lambda: tmp_path / "m.jsonl")


def _answer_body(action="resume", by="human"):
    return andon_mod._answer_comment(ANDON_ID, action, by)


def test_answer_by_reader_leaves_andon_open():
    client = Client(_andon(), permissions={"reader": "read"})
    client.add("reader", _answer_body())
    assert [a.id for a in list_open(client)] == [ANDON_ID]


def test_answer_by_writer_closes_andon():
    client = Client(_andon(), permissions={"writer": "write"})
    client.add("writer", _answer_body())
    assert list_open(client) == []


def test_record_and_note_by_reader_are_ignored():
    client = Client(permissions={"reader": "read"})
    client.add("reader", to_comment(_andon()))
    assert list_open(client) == [] and list_open_records(client) == []
    client.add(TOKEN, to_comment(_andon()))
    client.add("reader", andon_mod._note_comment(ANDON_ID, "k", "v"))
    (rec,) = list_open_records(client)
    assert "k" not in rec["notes"]


def test_premise_confirmed_by_reader_is_not_confirmed():
    client = Client(permissions={"reader": "read"})
    client.add("reader", _answer_body("premise_confirmed"))
    trust = trusted_andon_comments(client, ISSUE)
    assert not premise_confirmed(list(trust.comments), ISSUE, "review")
    assert open_andon_kinds(list(trust.comments)) == frozenset()


@pytest.mark.parametrize("by", ["human", "agent", "rule:r", "observe"])
def test_answer_by_token_login_closes(by):
    client = Client(_andon())
    answer(client, ANDON_ID, "premise_confirmed", answered_by=by)
    assert len(client.posted) == 1
    assert list_open(client) == []


def test_answer_if_open_closes():
    client = Client(_andon())
    answer_if_open(client, ANDON_ID, "premise_confirmed")
    assert len(client.posted) == 1 and list_open(client) == []


def test_note_posts_and_counts():
    client = Client(_andon())
    note(client, ANDON_ID, "k", "v")
    assert len(client.posted) == 1


def _rule():
    from types import SimpleNamespace

    return SimpleNamespace(
        name="r", match={"step": "review"}, action="premise_confirmed", max_per_issue=1
    )


def test_auto_answer_plan_and_apply_close():
    client = Client(_andon())
    plan = plan_auto_answers(client, (_rule(),))
    assert len(plan.answers) == 1
    apply_auto_answers(client, plan)
    assert list_open(client) == []


def test_unreadable_trust_posts_nothing(caplog):
    client = Client(_andon(), unreadable=True)
    client.add("someone", _answer_body())
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        with pytest.raises(CommentTrustUnavailableError):
            answer(client, ANDON_ID, "premise_confirmed")
        answer_if_open(client, ANDON_ID, "premise_confirmed")
        plan = plan_auto_answers(client, (_rule(),))
        assert plan.answers == []
        from issuesmith.andon import AutoAnswerPlan

        forced = AutoAnswerPlan(
            answers=[{"andon_id": ANDON_ID, "action": "premise_confirmed", "rule": "r", "issue": ISSUE}]
        )
        apply_auto_answers(client, forced)
        assert client.posted == []
    assert write_closed_andons(client, ISSUE, after="x") == "x"
    text = caplog.text
    assert "Issue #7" in text and "someone" in text and "permission_unreadable" in text
    assert trusted_andon_comments(client, ISSUE).trust_blocked

