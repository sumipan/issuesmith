"""Shared ``ghdag trigger`` command builder and its four call sites."""
from __future__ import annotations

import logging
import subprocess
import sys

import pytest
import yaml

from issuesmith.diagnose import DiagnosePlan
from issuesmith.ghdag_trigger import ghdag_trigger_command


@pytest.fixture
def cfg(monkeypatch, tmp_path, pytestconfig):
    from issuesmith.config import get_config, reset_config_cache

    for name in list(__import__("os").environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    data = yaml.safe_load(bundled.read_text(encoding="utf-8"))
    root = tmp_path / "root"
    root.mkdir()
    paths = dict(data.get("paths") or {})
    paths.update(
        workflow="workflows/develop/workflow.yml",
        exec_jsonl="state/exec.jsonl",
        queue="state/queue.jsonl",
        queue_state="state/queue_state.json",
        queue_lock="state/queue.lock",
        done_dir="state/done",
    )
    data["paths"] = paths
    path = root / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    yield get_config()
    reset_config_cache()


def _expected(cfg, issue, handler, workflow=None, exec_jsonl=None):
    return [
        sys.executable, "-m", "ghdag", "trigger", str(issue),
        "--handler", handler,
        "--workflow", workflow or cfg.workflow_name(),
        "--workflows-dir", str(cfg.paths.workflow.parent.parent),
        "--exec-jsonl", str(exec_jsonl or cfg.paths.exec_jsonl),
    ]


def test_command_plain(cfg):
    argv, cwd = ghdag_trigger_command(cfg, 7, "h")
    assert argv == _expected(cfg, 7, "h")
    assert cwd == cfg.root


def test_command_redispatch_and_overrides(cfg, tmp_path):
    ej = tmp_path / "x.jsonl"
    argv, cwd = ghdag_trigger_command(
        cfg, 7, "h", workflow="ns", exec_jsonl=ej, redispatch_reason="r"
    )
    assert argv == _expected(cfg, 7, "h", "ns", ej) + ["--redispatch", "--reason", "r"]
    assert cwd == cfg.root


class _Recorder:
    def __init__(self, rc=0, stderr="", exc=None):
        self.calls = []
        self.rc, self.stderr, self.exc = rc, stderr, exc

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.rc, stdout="", stderr=self.stderr)


class _Client:
    pass


@pytest.fixture(autouse=True)
def _no_note(monkeypatch):
    import issuesmith.diagnose as diagnose

    monkeypatch.setattr(diagnose, "note", lambda *a, **k: None)


def _plan(cfg):
    return DiagnosePlan(
        requested=[
            {"andon_id": "a1", "issue": 7, "handler": "diagnose", "namespace": cfg.workflow_name()}
        ]
    )


def _run_all(cfg, monkeypatch, rec):
    import issuesmith.andon as andon
    import issuesmith.diagnose as diagnose
    import issuesmith.queue as queue

    monkeypatch.setattr(subprocess, "run", rec)
    out = {}
    out["andon"] = andon._ghdag_redispatch(cfg, 7, "h", "r")
    out["queue"] = queue._trigger_ghdag_redispatch(7, "h", "r")
    out["diagnose"] = diagnose.apply_diagnose_plan(
        _Client(), _plan(cfg), exec_jsonl=cfg.paths.exec_jsonl
    )
    return out


def test_parity_from_non_root_cwd(cfg, monkeypatch):
    rec = _Recorder()
    _run_all(cfg, monkeypatch, rec)
    assert len(rec.calls) == 3
    for argv, kw in rec.calls:
        assert argv[:4] == [sys.executable, "-m", "ghdag", "trigger"]
        assert "--workflows-dir" in argv
        assert argv[argv.index("--workflows-dir") + 1] == str(cfg.paths.workflow.parent.parent)
        assert argv[argv.index("--exec-jsonl") + 1] == str(cfg.paths.exec_jsonl)
        assert argv[argv.index("--workflow") + 1] == cfg.workflow_name()
        assert kw["cwd"] == cfg.root
    heads = [a[: a.index("--exec-jsonl") + 2] for a, _ in rec.calls]
    # identical shape up to --exec-jsonl; only the handler value differs by site
    for h in heads:
        assert len(h) == len(heads[0])
        assert [x for i, x in enumerate(h) if i != 6] == [
            x for i, x in enumerate(heads[0]) if i != 6
        ]


def test_failure_handling(cfg, monkeypatch, caplog, capsys):
    import issuesmith.andon as andon
    import issuesmith.diagnose as diagnose
    import issuesmith.queue as queue

    rec = _Recorder(rc=3, stderr="boom")
    monkeypatch.setattr(subprocess, "run", rec)
    with caplog.at_level(logging.WARNING):
        assert andon._ghdag_redispatch(cfg, 7, "h", "r") == 3
    msgs = [r for r in caplog.records if "ghdag redispatch failed" in r.getMessage()]
    assert len(msgs) == 1 and msgs[0].levelno == logging.WARNING
    capsys.readouterr()
    assert queue._trigger_ghdag_redispatch(7, "h", "r") == 3
    assert "[issuesmith-queue] ghdag redispatch failed" in capsys.readouterr().err
    plan = diagnose.apply_diagnose_plan(_Client(), _plan(cfg), exec_jsonl=cfg.paths.exec_jsonl)
    (fail,) = plan.failures
    assert fail["operation"] == "trigger"
    assert fail["returncode"] == 3
    assert fail["stderr_tail"] == "boom"
    assert "stdout_tail" in fail


def test_oserror_handling(cfg, monkeypatch, caplog):
    import issuesmith.diagnose as diagnose

    monkeypatch.setattr(subprocess, "run", _Recorder(exc=OSError("nope")))
    plan = diagnose.apply_diagnose_plan(_Client(), _plan(cfg), exec_jsonl=cfg.paths.exec_jsonl)
    (fail,) = plan.failures
    assert fail["operation"] == "trigger" and fail["error"] == "nope"
