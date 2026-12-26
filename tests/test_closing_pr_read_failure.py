"""closing_pr_exists tells an unreadable PR list apart from an empty one."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from issuesmith import preconditions
from issuesmith.preconditions import (
    PreconditionContext,
    _closing_pr_exists,
    _find_merged_prs_closing_issue,
    find_open_prs_closing_issue,
)

N = 7
LOGGER = "issuesmith.preconditions"
NO_PR = "no open or merged PR with Closes #N"


class _Client:
    """Raw lists per state (an Exception value raises); pr_list per state."""

    def __init__(self, raw=None, listed=None):
        self.raw = raw or {}
        self.listed = listed or {}

    def api_request(self, path, **kwargs):
        if path.startswith("pulls?"):
            state = path.split("state=")[1].split("&")[0]
            if state not in self.raw:
                raise RuntimeError("no raw list")
            value = self.raw[state]
            if isinstance(value, Exception):
                raise value
            return value
        raise KeyError(path)

    def pr_list(self, state="open", limit=100):
        value = self.listed.get(state, [])
        if isinstance(value, Exception):
            raise value
        return value


def _config():
    phase = SimpleNamespace(name="pr")
    return SimpleNamespace(repo="o/r", closing_phase=lambda: phase)


@pytest.fixture(autouse=True)
def _progress(monkeypatch):
    status = {"value": "pending"}
    monkeypatch.setattr(
        "issuesmith.projection.issue_progress",
        lambda labels, _x, config: SimpleNamespace(status=lambda name: status["value"]),
    )
    return status


def _ctx(client):
    return PreconditionContext(
        issue={"body": "", "state": "OPEN"}, labels=set(), client=client, issue_number=N
    )


def _closing_pr(**extra):
    return {"number": 1, "title": "t", "body": f"Closes #{N}", **extra}


def test_both_reads_fail(caplog):
    err = RuntimeError("token expired")
    client = _Client(raw={"open": err, "closed": err}, listed={"open": err, "closed": err})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ok, reason = _closing_pr_exists(_ctx(client), _config())
    assert ok is False
    assert reason.startswith("could not read PR list")
    assert "RuntimeError" in reason and "token expired" in reason
    assert any(r.levelno == logging.WARNING and f"#{N}" in r.getMessage() for r in caplog.records)


def test_closed_read_fails_open_empty(caplog):
    err = RuntimeError("rate limited")
    client = _Client(raw={"open": [], "closed": err}, listed={"closed": err})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ok, reason = _closing_pr_exists(_ctx(client), _config())
    assert ok is False
    assert reason.startswith("could not read PR list")
    assert "closed" in reason and "RuntimeError" in reason and "rate limited" in reason
    assert "open:" not in reason
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_readable_and_empty():
    client = _Client(raw={"open": [{"number": 2, "body": "x"}], "closed": []})
    assert _closing_pr_exists(_ctx(client), _config()) == (False, NO_PR)


def test_pr_list_fallback_finds_open_pr():
    client = _Client(raw={}, listed={"open": [_closing_pr()]})
    assert _closing_pr_exists(_ctx(client), _config()) == (True, "ok")


def test_open_fails_but_merged_found():
    err = RuntimeError("boom")
    client = _Client(
        raw={"open": err, "closed": [_closing_pr(merged_at="2030-01-01T00:00:00Z")]},
        listed={"open": err},
    )
    assert _closing_pr_exists(_ctx(client), _config()) == (True, "already_merged")


def test_open_fails_merged_found_closing_phase_done(_progress):
    _progress["value"] = "done"
    err = RuntimeError("boom")
    client = _Client(
        raw={"open": err, "closed": [_closing_pr(merged_at="2030-01-01T00:00:00Z")]},
        listed={"open": err},
    )
    assert _closing_pr_exists(_ctx(client), _config()) == (False, NO_PR)


def test_wrappers_return_empty_when_reads_fail():
    err = RuntimeError("token expired")
    client = _Client(raw={"open": err, "closed": err}, listed={"open": err, "closed": err})
    assert find_open_prs_closing_issue(client, N) == []
    assert _find_merged_prs_closing_issue(client, N) == []


def test_issue_state_with_unreadable_open_list(tmp_config, tmp_path, monkeypatch):
    from ghdag.forge import get_forge

    from issuesmith.diagnose import issue_state

    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    forge = get_forge()
    number = forge.issue_create("t", "## Dependencies\n\nnone\n")

    class _Failing:
        def __getattr__(self, name):
            return getattr(forge, name)

        def api_request(self, path, **kwargs):
            if path.startswith("pulls?"):
                raise RuntimeError("token expired")
            raise KeyError(path)

        def pr_list(self, *args, **kwargs):
            raise RuntimeError("token expired")

    state = issue_state(_Failing(), {"issue": number, "facts": {}})
    assert state["pr_head"] == ""
