from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pytest

from issuesmith.contract import ANDON_KINDS
from issuesmith.gate_registry import Violation
from issuesmith.repair import RequiresResult, apply_auto_fixes


@pytest.mark.parametrize("module_name", ["issuesmith.gates.command", "issuesmith.gates.worktree"])
def test_baseline_ref_logs_on_failure(module_name, monkeypatch, caplog):
    mod = importlib.import_module(module_name)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))
    with caplog.at_level(logging.WARNING):
        assert mod._baseline_ref(Path("/w"), "main") == "origin/main"
    w = [r for r in caplog.records if r.name == module_name and r.levelno == logging.WARNING]
    assert len(w) == 1 and "git merge-base" in w[0].getMessage()
def test_reconcile_list_issues_logs(tmp_path, monkeypatch, pytestconfig, caplog):
    from issuesmith.config import reset_config_cache

    monkeypatch.setenv(
        "ISSUESMITH_CONFIG",
        str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"),
    )
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(tmp_path))
    reset_config_cache()

    from issuesmith.ops.labels import reconcile

    class C:
        list_issues = staticmethod(lambda **_k: (_ for _ in ()).throw(RuntimeError()))
        api_request = staticmethod(lambda *_a, **_k: [])
        get_issue_comments = staticmethod(lambda *_a, **_k: [])

    with caplog.at_level(logging.WARNING):
        assert reconcile(C()) == []
    w = [r for r in caplog.records if r.name == "issuesmith.ops.labels" and r.levelno == logging.WARNING and "reconcile:" in r.getMessage()]
    assert len(w) == len(ANDON_KINDS)

def test_apply_auto_fixes_logs(caplog):
    class G:
        fix = staticmethod(lambda _i: (_ for _ in ()).throw(RuntimeError()))

    v = Violation("mygate.rule", "error", "m", None, True, None)
    with caplog.at_level(logging.WARNING):
        out, _ = apply_auto_fixes(RequiresResult(blocking=[v]), {"mygate": G()}, None)
    w = [r for r in caplog.records if r.name == "issuesmith.repair" and r.levelno == logging.WARNING]
    assert out.blocking == [v] and not out.auto_fixed and len(w) == 1 and "mygate" in w[0].getMessage()

def test_record_p0_trip_metric_logs(monkeypatch, pytestconfig, caplog):
    from issuesmith.config import get_config, reset_config_cache
    from issuesmith.scope_gate import record_p0_trip_metric

    y = str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml")
    monkeypatch.setenv("ISSUESMITH_CONFIG", y)
    reset_config_cache()
    monkeypatch.setattr(
        "issuesmith.scope_gate.append_event",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError()),
    )
    with caplog.at_level(logging.DEBUG):
        record_p0_trip_metric(get_config(), 7)
    d = [r for r in caplog.records if r.name == "issuesmith.scope_gate" and r.levelno == logging.DEBUG]
    assert len(d) == 1 and "scope_gate.p0_trip" in d[0].getMessage()
