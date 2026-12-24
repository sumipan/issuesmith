"""AndonRecord naming, kind validation and unknown-kind comment handling."""
from __future__ import annotations

import logging

import pytest

from issuesmith.contract import ANDON_KINDS
from issuesmith.errors import InvalidValueError

ISSUE = 7


@pytest.fixture(autouse=True)
def _config(monkeypatch, pytestconfig):
    from issuesmith.config import reset_config_cache

    for name in list(__import__("os").environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(bundled))
    reset_config_cache()
    yield
    reset_config_cache()


def _record(kind="broken", **kw):
    from issuesmith.andon import AndonRecord

    return AndonRecord(id=kw.pop("id", "a"), kind=kind, issue=ISSUE, step="s", summary="x", **kw)


def test_alias_removed():
    from issuesmith import andon
    from issuesmith.contract import Andon

    assert not hasattr(andon, "Andon")
    assert "Andon" not in andon.__all__ and "AndonRecord" in andon.__all__
    with pytest.raises(ImportError):
        import importlib

        mod = importlib.import_module("issuesmith.andon")
        try:
            getattr(mod, "Andon")
        except AttributeError as e:
            raise ImportError(str(e)) from e
    assert Andon is not andon.AndonRecord


def test_invalid_kind_raises_in_both_classes():
    from issuesmith.contract import Andon

    for build in (lambda: Andon(kind="nope"), lambda: _record("nope")):
        with pytest.raises(InvalidValueError) as exc:
            build()
        for kind in ("broken", "decision", "blocked", "nope"):
            assert kind in str(exc.value)


@pytest.mark.parametrize("kind", ANDON_KINDS)
def test_valid_kinds_construct(kind):
    from issuesmith.contract import Andon

    assert Andon(kind=kind).kind == kind
    assert _record(kind).kind == kind


def _bad_comment():
    from issuesmith.andon import to_comment

    good = to_comment(_record("blocked", id="bad"))
    assert "kind: blocked" in good
    return good.replace("kind: blocked", "kind: nope")


def test_from_comment_skips_unknown_kind(caplog):
    from issuesmith.andon import from_comment

    with caplog.at_level(logging.WARNING, logger="issuesmith.andon"):
        assert from_comment(_bad_comment()) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(ISSUE) in warnings[0].getMessage()


class _Client:
    def __init__(self, comments):
        self.comments = comments

    def list_issues(self, label=None, state=None):
        return [{"number": ISSUE, "body": ""}]

    def get_issue_comments(self, number):
        return self.comments


def _client():
    from issuesmith.andon import to_comment

    return _Client(
        [
            {"body": to_comment(_record("blocked", id="good")), "created_at": "2026-01-01T00:00:00Z"},
            {"body": _bad_comment(), "created_at": "2026-01-01T00:01:00Z"},
        ]
    )


def test_list_open_records_skips_unknown_kind():
    from issuesmith.andon import list_open_records

    assert [r["id"] for r in list_open_records(_client())] == ["good"]


def test_andon_list_cli_succeeds(monkeypatch):
    import ghdag.forge

    from issuesmith import cli

    client = _client()
    monkeypatch.setattr(ghdag.forge, "get_forge", lambda *a, **k: client)
    with pytest.raises(SystemExit) as exc:
        cli.main(["andon", "list"])
    assert exc.value.code == 0
