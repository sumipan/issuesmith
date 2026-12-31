"""Redo repair of a checked step when the implementation role is paused.

Covered: a paused implementation role at redo attempt 2 hands the task back as a wait
reply (exit 0, no andon, no engine process); the resume time of a signal that has one
reaches the ``after`` field; the repair runs once after the pause is lifted; a repair
step that returns andon(broken) still ends with exit code 1 and an andon record.

Only process boundaries are faked: the implementation engine CLI is a stub on ``PATH``
and the forge is the local one under ``tmp_path``.
"""

from __future__ import annotations

import io
import json
import os
import stat
import textwrap
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.llm import ENGINE_SPECS
from ghdag.quota import QuotaGate

from issuesmith import engine
from issuesmith.andon import from_comment
from issuesmith.config import reset_config_cache
from issuesmith.ops import dispatch
from issuesmith.ops.redo_check import write_redo_section

_PATH = "".join(("P", "ATH"))
_ROLE = "implementation"

_SIGNAL_STEP = textwrap.dedent(
    """\
    from datetime import datetime, timezone
    from issuesmith.contract import RetryReason, RetrySignal

    def run(ctx):
        raise RetrySignal(
            reason=RetryReason.QUOTA_PAUSED,
            after=datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
            role="implementation",
            engines=("claude",),
            cause="rate_limited",
        )
    """
)
_ANDON_STEP = textwrap.dedent(
    """\
    from issuesmith.contract import Andon, StepResult

    def run(ctx):
        return StepResult(status="andon", andon=Andon(kind="broken", summary="repair broke"))
    """
)
_NOOP_STEP = "from issuesmith.contract import StepResult\n\ndef run(ctx):\n    return StepResult.done()\n"


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    mods = tmp_path / "mods" / "redo_wait_mods"
    mods.mkdir(parents=True)
    (mods / "__init__.py").write_text("")
    (mods / "maker.py").write_text(_NOOP_STEP)
    (mods / "signal_step.py").write_text(_SIGNAL_STEP)
    (mods / "andon_step.py").write_text(_ANDON_STEP)
    monkeypatch.syspath_prepend(str(tmp_path / "mods"))

    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "repair.md").write_text("repair $issue_number\n")
    state = tmp_path / "state"
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(state / "q.jsonl"),
        "queue_state": str(state / "s.json"),
        "queue_lock": str(state / "q.lock"),
        "metrics": str(state / "metrics.jsonl"),
        "quota_state": str(state / "quota.json"),
        "engine_state": str(state / "engine.yaml"),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "template_dir": str(templates),
    }
    data["steps"] = {
        "maker": {"module": "redo_wait_mods.maker", "requires": []},
        "maker_check": {"check_of": "maker"},
        "repair": {"module": "issuesmith.lines.develop.repair", "template": "repair.md"},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {"module": "x.y"})
    tmp_config.write_text(yaml.safe_dump(data))
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GHDAG_TASK_RECORDS",
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_REPAIR_ACTIVE",
    ):
        monkeypatch.delenv(name, raising=False)

    reason = tmp_path / "reason.md"
    with reason.open("w") as fh:
        write_redo_section(
            fh,
            {
                "step": "maker_check",
                "violations": [
                    {"rule_id": "check.wrong", "message": "fix the thing", "location": "a.py"}
                ],
            },
        )
    monkeypatch.setenv("GHDAG_REDO_ATTEMPT", "2")
    monkeypatch.setenv("GHDAG_REDO_REASON_PATH", str(reason))
    reset_config_cache()
    return tmp_path


def _gate(env) -> QuotaGate:
    return QuotaGate(state_path=env / "state" / "quota.json")


def _pause_role(env) -> None:
    now = datetime.now(timezone.utc)
    for name in engine.ROLE_ENGINES[_ROLE]:
        _gate(env).report(
            engine=name,
            status="paused",
            observed_at=now,
            resume_at=now + timedelta(hours=1),
            reason="test",
        )


def _lift_pause(env) -> None:
    (env / "state" / "quota.json").unlink()


def _stub_engine(env, monkeypatch):
    """Stub CLI of the implementation engine; returns the file that counts its runs."""
    cli = ENGINE_SPECS[engine.resolve(_ROLE).engine].cli
    bindir = env / "bin"
    bindir.mkdir()
    sink = io.StringIO()
    engine.emit_pipeline_reply("REPAIR_DONE", sink=sink)
    reply = env / "reply.json"
    reply.write_text(json.dumps({"type": "result", "result": sink.getvalue()}) + "\n")
    runs = env / "stub-runs"
    stub = bindir / cli
    stub.write_text(f"#!/bin/sh\ncat > /dev/null\necho run >> '{runs}'\ncat '{reply}'\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(_PATH, f"{bindir}{os.pathsep}{os.environ[_PATH]}")
    return runs


def _runs(runs) -> int:
    return len(runs.read_text().splitlines()) if runs.exists() else 0


def _andons(issue: int) -> list:
    return [
        r
        for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(issue))
        if r is not None
    ]


def _set_repair_module(env, module: str) -> None:
    data = yaml.safe_load(_config_path(env).read_text())
    data["steps"]["repair"]["module"] = module
    _config_path(env).write_text(yaml.safe_dump(data))
    reset_config_cache()


def _config_path(env):
    return next(p for p in env.iterdir() if p.is_file() and p.suffix in {".yaml", ".yml"})


def test_paused_implementation_role_waits_instead_of_failing(env, monkeypatch, capsys):
    runs = _stub_engine(env, monkeypatch)
    _pause_role(env)
    issue = get_forge().issue_create("t", "body")

    rc = dispatch.main(["maker", f"issue_number={issue}"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "status: wait_slot" in out or "status: wait_quota" in out
    assert _andons(issue) == []
    assert _runs(runs) == 0


def test_resume_time_of_the_signal_reaches_the_reply(env, monkeypatch, capsys):
    _set_repair_module(env, "redo_wait_mods.signal_step")
    issue = get_forge().issue_create("t", "body")

    rc = dispatch.main(["maker", f"issue_number={issue}"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "status: wait_quota" in out
    assert "after: 2031-01-02T03:04:05+00:00" in out
    assert _andons(issue) == []


def test_repair_runs_once_after_the_pause_is_lifted(env, monkeypatch, capsys):
    runs = _stub_engine(env, monkeypatch)
    _pause_role(env)
    issue = get_forge().issue_create("t", "body")

    assert dispatch.main(["maker", f"issue_number={issue}"]) == 0
    assert _runs(runs) == 0
    _lift_pause(env)
    capsys.readouterr()

    assert dispatch.main(["maker", f"issue_number={issue}"]) == 0

    assert _runs(runs) == 1
    assert "status: ok" in capsys.readouterr().out
    assert _andons(issue) == []


def test_repair_step_andon_still_fails_with_the_andon(env):
    _set_repair_module(env, "redo_wait_mods.andon_step")
    issue = get_forge().issue_create("t", "body")

    rc = dispatch.main(["maker", f"issue_number={issue}"])

    assert rc == 1
    records = _andons(issue)
    assert len(records) == 1
    assert records[0].kind == "broken"
    assert records[0].summary == "repair broke"
