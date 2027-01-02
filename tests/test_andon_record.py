"""AndonRecord naming, kind validation and unknown-kind comment handling."""
from __future__ import annotations

import logging

import pytest

from issuesmith.contract import ANDON_KINDS
from issuesmith.errors import InvalidValueError

ISSUE = 7


@pytest.fixture(autouse=True)
def _config(monkeypatch, pytestconfig, tmp_path):
    from issuesmith.config import reset_config_cache

    for name in list(__import__("os").environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    copy = tmp_path / "issuesmith.yaml"
    copy.write_text(bundled.read_text())
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(copy))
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
    repo = "o/r"

    def graphql(self, query, variables=None):
        return {"viewer": {"login": "bot"}}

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
            {"author": "bot", "body": to_comment(_record("blocked", id="good")), "created_at": "2026-01-01T00:00:00Z"},
            {"author": "bot", "body": _bad_comment(), "created_at": "2026-01-01T00:01:00Z"},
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


# --- cause of task.failed, oscillation and repair.gave_up -------------------


def _task_failed(**facts):
    return _record(rule_id="task.failed", facts={"rule_ids": ["task.failed"], **facts})


def test_task_failed_config_error_is_line_defect():
    from issuesmith.andon import classify_cause

    tail = "error[CONFIG_ERROR]: implementation engine must be one of: claude, codex"
    assert classify_cause(_task_failed(failure_class="PROCESS_ERROR", stderr_tail=tail)) == "line_defect"


def test_task_failed_paused_engines_is_transient():
    from issuesmith.andon import classify_cause
    from issuesmith.contract import RetryReason, RetrySignal

    tail = str(RetrySignal(reason=RetryReason.QUOTA_PAUSED, role="implementation"))
    assert classify_cause(_task_failed(failure_class="PROCESS_ERROR", stderr_tail=tail)) == "transient"
    assert classify_cause(_task_failed(stderr_tail="wait cause=route_empty")) == "transient"


def test_task_failed_without_markers_is_unknown():
    from issuesmith.andon import classify_cause

    assert classify_cause(_task_failed(failure_class="PROCESS_ERROR", stderr_tail="boom")) == "unknown"
    assert classify_cause(_task_failed(failure_class="PROCESS_ERROR", stderr_tail=5)) == "unknown"


def test_task_failed_failure_class_still_classifies():
    from issuesmith.andon import classify_cause

    assert classify_cause(_task_failed(failure_class="TIMEOUT")) == "transient"
    assert classify_cause(_task_failed(failure_class="AUTH")) == "environment"


def test_review_diff_andons_have_their_own_causes():
    from issuesmith.andon import classify_cause

    assert classify_cause(_record(kind="blocked", rule_id="review.empty_diff")) == "contention"
    assert classify_cause(_record(rule_id="review.diff_failed")) == "environment"
    assert classify_cause(_record(rule_id="review.review")) == "review_failed"


def test_gave_up_is_base_failure_only_with_base_ids():
    from issuesmith.andon import answer_actions, classify_cause, fix_kinds_for

    plain = _record(kind="decision", rule_id="repair.gave_up", facts={})
    assert classify_cause(plain) == "issue_design"
    based = _record(
        kind="decision",
        rule_id="repair.gave_up",
        facts={"base_failure_test_ids": ["tests/test_a.py::test_x"]},
    )
    assert classify_cause(based) == "base_failure"
    empty = _record(kind="decision", rule_id="repair.gave_up", facts={"base_failure_test_ids": []})
    assert classify_cause(empty) == "issue_design"
    actions = answer_actions(based)
    assert not any(a.get("agent_may_answer") for a in actions)
    assert fix_kinds_for(based, actions) == ["fix_line"]


_MODEL_ID = "review.review.model_unavailable"


def _model_andon(rule_id=_MODEL_ID, options=()):
    return _record(
        kind="broken",
        rule_id="",
        options=list(options),
        facts={"rule_ids": [rule_id], "failed_step": "review"},
    )


def test_model_unavailable_is_line_defect_without_default_resume():
    from issuesmith.andon import answer_actions, classify_cause, fix_kinds_for

    andon = _model_andon()
    assert classify_cause(andon) == "line_defect"
    actions = answer_actions(andon)
    assert not [a for a in actions if a["op"] == "resume" and a["source"] == "default"]
    assert any(a["action"] == "resume_from_review" for a in actions)
    assert not any(a["agent_may_answer"] for a in actions)
    assert fix_kinds_for(andon, actions) == ["fix_line"]


def test_engine_error_stays_transient_with_default_resume():
    from issuesmith.andon import answer_actions, classify_cause

    andon = _model_andon("review.review.engine_error")
    assert classify_cause(andon) == "transient"
    [resume] = [a for a in answer_actions(andon) if a["action"] == "resume_from_review"]
    assert resume["source"] == "default" and resume["agent_may_answer"] is True


def test_auto_answer_refuses_resume_for_model_unavailable():
    from types import SimpleNamespace

    from issuesmith.andon import plan_auto_answers, to_comment

    andon = _model_andon()

    class Client:
        repo = "o/r"

        def graphql(self, query, variables=None):
            return {"viewer": {"login": "bot"}}

        def list_issues(self, label=None, state=None):
            return [{"number": ISSUE}] if label and label.startswith("issuesmith:andon-") else []

        def get_issue_comments(self, number):
            return [{"author": "bot", "body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}]

    rule = SimpleNamespace(
        name="r", match={"step": "s"}, action="resume_from_review", max_per_issue=1
    )
    plan = plan_auto_answers(Client(), (rule,))
    assert plan.answers == []
    [esc] = plan.escalations
    assert (esc["kind"], esc["reason"]) == ("auto_answer_refused", "model_unavailable")
