import ast
import logging
from types import SimpleNamespace as NS

import pytest

_SCAN = ("src/issuesmith/queue.py", "src/issuesmith/ops/dispatch.py")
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


def _log_at(caplog, logger, level, fn, *args):
    with caplog.at_level(level, logger=logger):
        fn(*args)
    return next(r for r in caplog.records if "boom" in r.message)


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
