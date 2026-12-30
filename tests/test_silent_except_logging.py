import ast
import logging
from types import SimpleNamespace as NS

import pytest

_SCAN = (
    "src/issuesmith/andon.py",
    "src/issuesmith/lanes.py",
    "src/issuesmith/milestone.py",
    "src/issuesmith/observe/__init__.py",
    "src/issuesmith/ops/dispatch.py",
    "src/issuesmith/preconditions.py",
    "src/issuesmith/queue.py",
)
_BOOM = RuntimeError("boom")


@pytest.fixture(autouse=True)
def _bundled_config(monkeypatch, pytestconfig):
    from issuesmith.config import reset_config_cache

    monkeypatch.setenv("ISSUESMITH_CONFIG", str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"))
    reset_config_cache()


def test_ast_no_silent_exception_handlers(pytestconfig):
    for rel in _SCAN:
        for node in ast.walk(ast.parse((pytestconfig.rootpath / rel).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name) and node.type.id == "Exception":
                if len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue)):
                    raise AssertionError(f"{rel}:{node.lineno} silent except Exception")


def _log_at(caplog, logger, level, fn, *args, **kwargs):
    with caplog.at_level(level, logger=logger):
        out = fn(*args)
    if "expect" in kwargs:
        assert out == kwargs["expect"]
    needle = kwargs.get("needle", "boom")
    return next(r for r in caplog.records if needle in r.message)


def test_safe_record_metrics_logs_debug(monkeypatch, caplog):
    monkeypatch.setattr("issuesmith.repair.record_metrics", lambda *a, **k: (_ for _ in ()).throw(_BOOM))
    from issuesmith.ops.dispatch import _safe_record_metrics
    assert _log_at(caplog, "issuesmith.ops.dispatch", logging.DEBUG, _safe_record_metrics, "evt", "step", 9).levelno == logging.DEBUG


def test_record_review_reverts_logs_debug(monkeypatch, caplog):
    monkeypatch.setattr("issuesmith.ops.dispatch.get_config", lambda: (_ for _ in ()).throw(_BOOM))
    from issuesmith.ops.dispatch import _record_review_reverts
    assert _log_at(caplog, "issuesmith.ops.dispatch", logging.DEBUG, _record_review_reverts, {}, "step", 9).levelno == logging.DEBUG


def test_record_preexisting_violations_logs_warning(monkeypatch, caplog):
    monkeypatch.setattr("issuesmith.ops.dispatch._safe_record_metrics", lambda *a, **k: None)
    monkeypatch.setattr("issuesmith.ops.dispatch.get_forge", lambda: NS(issue_comment=lambda *a, **k: (_ for _ in ()).throw(_BOOM)))
    from issuesmith.ops.dispatch import _record_preexisting_violations
    rec = _log_at(caplog, "issuesmith.ops.dispatch", logging.WARNING, _record_preexisting_violations, [NS(rule_id="r", message="m")], "step", {}, 9)
    assert rec.levelno == logging.WARNING and "#9" in rec.message


def test_sync_deletion_refs_comments_logs_warning(caplog):
    from issuesmith.queue import PlanEntry, QueuePlan, _sync_deletion_refs_comments
    plan = QueuePlan(0, (PlanEntry("rid", 9, "p", None, "wait", "deletion_refs", ""),), False)
    rec = _log_at(caplog, "issuesmith.queue", logging.WARNING, _sync_deletion_refs_comments, NS(), NS(issue_get=lambda *a, **k: (_ for _ in ()).throw(_BOOM)), plan)
    assert rec.levelno == logging.WARNING and "#9" in rec.message


def test_release_finished_in_flight_logs_warning(caplog):
    from issuesmith.queue import _release_finished_in_flight
    released: list[int] = []
    snap = NS(in_flight=[{"issue": 9}])
    store = NS(snapshot=lambda: snap, remove_in_flight=released.append, drop_stopped_issue=lambda *a: None)
    rec = _log_at(caplog, "issuesmith.queue", logging.WARNING, _release_finished_in_flight, store, NS(issue_get=lambda *a, **k: (_ for _ in ()).throw(_BOOM)), [])
    assert not released and rec.levelno == logging.WARNING and "#9" in rec.message


def _raise(*_a, **_k):
    raise _BOOM


def test_widen_handlers_log_warning(monkeypatch, caplog):
    from issuesmith.andon import _handle_widen_action

    monkeypatch.setattr("issuesmith.body_editor.replace_allow_paths", lambda *a, **k: None)
    bad = NS(issue_get=lambda *a, **k: {"body": "```yaml\n: [\n```"}, issue_comment=lambda *a, **k: None)
    _log_at(caplog, "issuesmith.andon", logging.WARNING, _handle_widen_action, bad, 9, "step", ["f"], expect="widen for #9: no yaml metadata block in the Issue body", needle="allow_paths yaml")
    body = "```yaml\nallow_paths: []\n```"
    _log_at(caplog, "issuesmith.andon", logging.WARNING, _handle_widen_action, NS(issue_get=lambda *a, **k: {"body": body}, issue_comment=_raise), 9, "step", ["f"], expect="widen for #9: no yaml metadata block in the Issue body")
    monkeypatch.setattr("issuesmith.body_editor.replace_allow_paths", lambda b, p: b + "\n")
    monkeypatch.setattr("issuesmith.andon.resume", _raise)
    caplog.clear()
    c = NS(issue_get=lambda *a, **k: {"body": body}, issue_update=lambda *a, **k: None, issue_comment=lambda *a, **k: None)
    _log_at(caplog, "issuesmith.andon", logging.WARNING, _handle_widen_action, c, 9, "prepare", ["f"], expect="resume from prepare for #9 raised RuntimeError: boom", needle="resume")
    assert "prepare" in caplog.records[-1].message


@pytest.mark.parametrize("logger,run,milestone", [
    ("issuesmith.lanes", lambda: (__import__("issuesmith.lanes", fromlist=["fetch_issue_views"]).fetch_issue_views, (NS(issue_get=_raise), [9]), {}), False),
    ("issuesmith.observe", lambda: (__import__("issuesmith.observe", fromlist=["ObserveSnapshot"]).ObserveSnapshot(max_api_calls=5).get_issue, (NS(issue_get=_raise), 9), None), False),
    ("issuesmith.milestone", lambda: (__import__("issuesmith.milestone", fromlist=["advance_milestone_chains"]).advance_milestone_chains, (NS(prune_milestone_chains=lambda: [], snapshot=lambda: None, get_milestone_chain=lambda n: {}), NS(issue_get=_raise), NS(milestone_chain=NS(enabled=True))), None), True),
    ("issuesmith.preconditions", lambda: (getattr(__import__("issuesmith.preconditions", fromlist=["x"]), "find_open_prs_closing_issue"), (NS(pr_list=lambda **k: [{"number": 5}], pr_get=_raise), 9), []), False),
    ("issuesmith.preconditions", lambda: (lambda *a, **k: getattr(__import__("issuesmith.preconditions", fromlist=["x"]), "_lookup_merged_prs_closing_issue")(*a, **k)[0], (NS(pr_list=lambda **k: [{"number": 5, "merged": True}], pr_get=_raise), 9), []), False),
])
def test_swallowed_forge_errors_log_warning(caplog, monkeypatch, logger, run, milestone):
    if milestone:
        monkeypatch.setattr("issuesmith.milestone._candidate_parents", lambda *a, **k: {9})
    callee, args, expect = run()
    rec = _log_at(caplog, logger, logging.WARNING, callee, *args, expect=expect)
    assert rec.levelno == logging.WARNING and ("#9" in rec.message or "5" in rec.message)


def _warnings(caplog, name):
    return [r for r in caplog.records if r.name == name and r.levelno == logging.WARNING]


def test_consolidated_into_warns_on_read_failure(caplog):
    from issuesmith.milestone import _consolidated_into

    def _raise(_n):
        raise _BOOM

    with caplog.at_level(logging.WARNING, logger="issuesmith.milestone"):
        assert _consolidated_into(NS(get_issue_comments=_raise), 9) is None
    recs = _warnings(caplog, "issuesmith.milestone")
    assert len(recs) == 1 and "#9" in recs[0].getMessage() and "boom" in recs[0].getMessage()


def test_consolidated_into_quiet_on_success(caplog):
    from issuesmith.milestone import _consolidated_into, _consolidated_marker

    comments = [{"body": _consolidated_marker(12)}]
    with caplog.at_level(logging.WARNING, logger="issuesmith.milestone"):
        assert _consolidated_into(NS(get_issue_comments=lambda n: comments), 9) == 12
    assert not _warnings(caplog, "issuesmith.milestone")


def test_raw_pr_list_warns_on_failure(monkeypatch, caplog):
    from issuesmith import preconditions

    def _raise(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(preconditions, "api_request", _raise)
    with caplog.at_level(logging.DEBUG, logger="issuesmith.preconditions"):
        assert preconditions._raw_pr_list(NS(), "open") is None
    recs = _warnings(caplog, "issuesmith.preconditions")
    assert len(recs) == 1 and "open" in recs[0].getMessage() and "boom" in recs[0].getMessage()


def test_raw_pr_list_no_warning_without_api_request_or_on_list(monkeypatch, caplog):
    from issuesmith import preconditions

    def _ni(*a, **k):
        raise NotImplementedError

    monkeypatch.setattr(preconditions, "api_request", _ni)
    with caplog.at_level(logging.DEBUG, logger="issuesmith.preconditions"):
        assert preconditions._raw_pr_list(NS(), "open") is None
    assert not _warnings(caplog, "issuesmith.preconditions")
    monkeypatch.setattr(preconditions, "api_request", lambda *a, **k: [{"number": 1}, 5])
    with caplog.at_level(logging.DEBUG, logger="issuesmith.preconditions"):
        assert preconditions._raw_pr_list(NS(), "open") == [{"number": 1}]
    assert not _warnings(caplog, "issuesmith.preconditions")


def test_record_verify_check_metrics_warns_on_failure(monkeypatch, caplog):
    from issuesmith.step_verify import _record_verify_check_metrics

    def _raise(*a, **k):
        raise _BOOM

    monkeypatch.setattr("issuesmith.metrics_events.append_event", _raise)
    with caplog.at_level(logging.WARNING, logger="issuesmith.step_verify"):
        assert _record_verify_check_metrics("design", 9, []) is None
    recs = _warnings(caplog, "issuesmith.step_verify")
    assert len(recs) == 1 and "#9" in recs[0].getMessage() and "boom" in recs[0].getMessage()


def test_record_verify_check_metrics_quiet_on_success(monkeypatch, caplog):
    from issuesmith.step_verify import _record_verify_check_metrics

    monkeypatch.setattr("issuesmith.metrics_events.append_event", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger="issuesmith.step_verify"):
        assert _record_verify_check_metrics("design", 9, []) is None
    assert not _warnings(caplog, "issuesmith.step_verify")


def _parent_body():
    from issuesmith.config import get_config

    return f"{get_config().language.parent_issue_label}: #42\n"


def test_body_with_sub_blocks_warns_on_parent_read_failure(monkeypatch, caplog):
    from issuesmith.gate_rules.scope_coupling import _body_with_sub_blocks

    def _raise(*a, **k):
        raise _BOOM

    monkeypatch.setattr("ghdag.forge.get_forge", lambda: NS(issue_get=_raise))
    with caplog.at_level(logging.WARNING, logger="issuesmith.gate_rules.scope_coupling"):
        assert _body_with_sub_blocks(_parent_body()) is None
    recs = _warnings(caplog, "issuesmith.gate_rules.scope_coupling")
    assert len(recs) == 1 and "#42" in recs[0].getMessage() and "boom" in recs[0].getMessage()


def test_body_with_sub_blocks_quiet_when_parent_readable(monkeypatch, caplog):
    from issuesmith.gate_rules.scope_coupling import _body_with_sub_blocks

    monkeypatch.setattr("ghdag.forge.get_forge", lambda: NS(issue_get=lambda *a, **k: {"body": "plain"}))
    with caplog.at_level(logging.WARNING, logger="issuesmith.gate_rules.scope_coupling"):
        assert _body_with_sub_blocks(_parent_body()) is None
    assert not _warnings(caplog, "issuesmith.gate_rules.scope_coupling")
