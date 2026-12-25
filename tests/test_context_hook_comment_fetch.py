import logging

import ghdag.forge

from issuesmith.context_hook import _fetch_issue_comments_from_api

LOGGER = "issuesmith.context_hook"


class FakeForge:
    def __init__(self, comments, issue):
        self._comments = comments
        self._issue = issue
        self.issue_get_calls = 0

    def get_issue_comments(self, number):
        if isinstance(self._comments, Exception):
            raise self._comments
        return self._comments

    def issue_get(self, number, fields=None):
        self.issue_get_calls += 1
        if isinstance(self._issue, Exception):
            raise self._issue
        return self._issue


def install(monkeypatch, forge):
    monkeypatch.setattr(ghdag.forge, "get_forge", lambda **kw: forge)


def warnings(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def test_fallback_to_issue_get_logs_one_warning(monkeypatch, caplog):
    install(monkeypatch, FakeForge(RuntimeError("boom-1"), {"comments": [{"body": "b"}]}))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = _fetch_issue_comments_from_api(7, "example/target-repo")
    assert result == [{"body": "b"}]
    recs = warnings(caplog)
    assert len(recs) == 1
    msg = recs[0].getMessage()
    assert "7" in msg and "example/target-repo" in msg and "boom-1" in msg


def test_both_fail_returns_empty_and_logs_two_warnings(monkeypatch, caplog):
    install(monkeypatch, FakeForge(RuntimeError("boom-1"), RuntimeError("boom-2")))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = _fetch_issue_comments_from_api(7, "example/target-repo")
    assert result == []
    recs = warnings(caplog)
    assert len(recs) == 2
    assert "boom-2" in recs[1].getMessage()


def test_success_returns_list_without_fallback_or_warning(monkeypatch, caplog):
    forge = FakeForge([{"body": "x"}], RuntimeError("unused"))
    install(monkeypatch, forge)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = _fetch_issue_comments_from_api(7, "example/target-repo")
    assert result == [{"body": "x"}]
    assert forge.issue_get_calls == 0
    assert warnings(caplog) == []
