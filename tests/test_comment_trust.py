"""Trust decision for marked Issue comments."""

from __future__ import annotations

import logging

import pytest

from issuesmith import comment_trust
from issuesmith.comment_trust import (
    CommentKind,
    CommentTrustUnavailableError,
    SkipReason,
    trusted_comments,
)
from issuesmith.context_hook import _pipeline_branch_kind, _pipeline_id_from_comments
from issuesmith.milestone import _consolidated_marker, _consolidated_into
from issuesmith.verbs.finalize import RESULT_MARKER, read_result, write_result


class _HttpError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"http {status_code}")
        self.status_code = status_code


class FakeClient:
    """A non-local client at the forge boundary."""

    def __init__(self, comments=(), *, viewer="bot", permissions=None, graphql_error=False,
                 permission_error=None, repo="o/r"):
        self.repo = repo
        self._comments = list(comments)
        self.viewer = viewer
        self.permissions = permissions or {}
        self.graphql_error = graphql_error
        self.permission_error = permission_error
        self.permission_calls: list[str] = []
        self.posted: list[str] = []

    def graphql(self, query, variables=None):
        if self.graphql_error:
            raise RuntimeError("no graphql")
        return {"viewer": {"login": self.viewer}}

    def api_request(self, path, **kwargs):
        self.permission_calls.append(path)
        if self.permission_error is not None:
            raise self.permission_error
        login = path.split("/")[-2]
        if login not in self.permissions:
            raise _HttpError(404)
        return {"permission": self.permissions[login]}

    def get_issue_comments(self, number):
        return list(self._comments)

    def issue_comment(self, number, body):
        self.posted.append(body)


def _c(author, body, cid=1):
    return {"id": cid, "author": author, "body": body}


def _marker(n=5, sid="aaaa1111"):
    return f"<!-- pipeline-branch: feat/issue-{n}-{sid} -->"


def _result(author):
    return _c(author, f"{RESULT_MARKER}\npr: 1\nmerge_commit: abc")


def test_read_permission_result_ignored_and_real_result_posted():
    client = FakeClient([_result("eve")], permissions={"eve": "read"})
    assert read_result(client, 5) is None
    assert write_result(client, 5, target_repo="o/r", pr="1", merge_commit="x", version="-")
    assert len(client.posted) == 1


def test_pipeline_branch_and_consolidation_by_reader_ignored():
    client = FakeClient(permissions={"eve": "read"})
    comments = [_c("eve", _marker())]
    t = trusted_comments(client, 5, comments, kind_of=_pipeline_branch_kind)
    assert _pipeline_id_from_comments(5, list(t.comments)) is None
    client._comments = [_c("eve", _consolidated_marker(7))]
    assert _consolidated_into(client, 5) is None


def test_trusted_accounts_accepted_any_case():
    client = FakeClient(permissions={"w": "write", "a": "admin"})
    comments = [_c("BoT", _marker(), 1), _c("w", _marker(5, "bbbb2222"), 2), _c("a", _marker(5, "cccc3333"), 3)]
    t = trusted_comments(client, 5, comments, kind_of=_pipeline_branch_kind)
    assert len(t.comments) == 3 and not t.skipped


def test_author_local_needs_permission_on_non_local_client():
    client = FakeClient(permissions={})
    t = trusted_comments(client, 5, [_c("local", _marker())], kind_of=_pipeline_branch_kind)
    assert t.skipped[0].reason is SkipReason.NO_WRITE_PERMISSION
    assert client.permission_calls


def test_unmarked_comment_kept_and_no_author_skipped():
    client = FakeClient()
    t = trusted_comments(
        client, 5, [_c("eve", "hello"), _c("", _marker())], kind_of=_pipeline_branch_kind
    )
    assert len(t.comments) == 1
    assert t.skipped[0].reason is SkipReason.NO_AUTHOR


def test_unreadable_blocks_and_posts_nothing():
    err = RuntimeError("down")
    client = FakeClient([_c("eve", _marker()), _result("eve")], graphql_error=True,
                        permission_error=err)
    t = trusted_comments(client, 5, client._comments, kind_of=_pipeline_branch_kind)
    assert t.trust_blocked
    assert _pipeline_id_from_comments(5, list(t.comments)) is None
    for _ in range(2):
        with pytest.raises(CommentTrustUnavailableError):
            write_result(client, 5, target_repo="o/r", pr="1", merge_commit="x", version="-")
    assert client.posted == []
    with pytest.raises(CommentTrustUnavailableError):
        read_result(client, 5)


def test_unknown_token_login_with_known_no_permission_is_blocked():
    client = FakeClient(graphql_error=True, permissions={"eve": "read"})
    t = trusted_comments(client, 5, [_c("eve", _marker())], kind_of=_pipeline_branch_kind)
    assert t.skipped[0].reason is SkipReason.TOKEN_LOGIN_UNREADABLE


def test_one_permission_request_and_warning_per_skipped_comment(caplog):
    body_secret = "SECRET-BODY"
    client = FakeClient(permissions={"eve": "read"})
    comments = [_c("eve", _marker() + body_secret, 100 + i) for i in range(5)]
    with caplog.at_level(logging.WARNING, logger="issuesmith.comment_trust"):
        t = trusted_comments(client, 42, comments, kind_of=_pipeline_branch_kind)
    assert len(client.permission_calls) == 1
    assert len(t.skipped) == 5
    recs = [r for r in caplog.records if r.name == "issuesmith.comment_trust"]
    assert len(recs) == 5
    msg = recs[0].getMessage()
    for part in ("#42", "100", "eve", "pipeline_branch", "no_write_permission"):
        assert part in msg
    assert body_secret not in "".join(r.getMessage() for r in recs)


def test_local_forge_accepts_local_only(env=None):
    from ghdag.forge import LocalForge

    client = LocalForge.__new__(LocalForge)
    comments = [_c("local", _marker(), 1), _c("alice", _marker(5, "bbbb2222"), 2)]
    t = trusted_comments(client, 5, comments, kind_of=_pipeline_branch_kind)
    assert [c["id"] for c in t.comments] == [1]
    assert t.skipped[0].kind is CommentKind.PIPELINE_BRANCH


def test_reset_clears_caches():
    client = FakeClient(permissions={"eve": "read"})
    kw = dict(kind_of=_pipeline_branch_kind)
    trusted_comments(client, 5, [_c("eve", _marker())], **kw)
    comment_trust.reset_trust_cache()
    trusted_comments(client, 5, [_c("eve", _marker())], **kw)
    assert len(client.permission_calls) == 2
