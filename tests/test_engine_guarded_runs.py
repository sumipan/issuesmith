"""``run_guarded`` and ``main(["run-guarded", ...])`` in ``issuesmith.engine``.

Covered: reply checking, the pre-LLM gate and its andon, the gates that run after
a success reply, the commits-past-base override, and the WIP commit that keeps
interrupted work.

Not covered: failures of the target setup step (``ensure_setup``) and telling
transient engine errors apart (rate limits, quota, ``ENGINE_ERROR`` retries).

Only process boundaries are faked: the forge is the local one under ``tmp_path``,
LLM replies come from ``scripted_replies``, and the engine CLI is an ``sh`` stub
on ``PATH`` (WIP test only). Worktrees are real git repositories with a bare
``origin``.
"""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith import env as env_mod
from issuesmith.andon import from_comment
from issuesmith.config import reset_config_cache

_PY = sys.executable
_FAILED = "STEP_FAILED"
_OK = "STEP_DONE"
_FIX_SCRIPT = (
    "import pathlib, subprocess;"
    "pathlib.Path('lint_ok').write_text('ok');"
    "subprocess.run(['git', 'add', 'lint_ok'], check=True);"
    "subprocess.run(['git', 'commit', '-q', '-m', 'fix lint'], check=True)"
)
_LINT_SCRIPT = (
    "import pathlib, sys; sys.exit(0 if pathlib.Path('lint_ok').exists() else 1)"
)
_REPAIR_STEP = (
    "import os, pathlib\n"
    "from issuesmith.contract import StepResult\n"
    "def run(ctx):\n"
    "    pathlib.Path(os.environ['REPAIR_PROBE']).write_text('called')\n"
    "    return StepResult.done()\n"
)
_SCOPE_BODY = "```yaml\nallow_paths:\n  - big/*.txt\n```\n"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _make_repo(root: Path, checks: dict) -> Path:
    """Repository on ``main`` with a bare ``origin`` that already has the push."""
    origin = root / "origin.git"
    work = root / "target"
    work.mkdir()
    _git(root, "init", "-q", "--bare", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / ".issuesmith").mkdir()
    (work / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(checks))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    return work


def _block(status: str) -> str:
    """Reply block text for ``status``, built by the engine itself."""
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


def _lint_checks(*, fix: bool) -> dict:
    lint: dict = {"command": [_PY, "-c", _LINT_SCRIPT]}
    if fix:
        lint["fix_command"] = [_PY, "-c", _FIX_SCRIPT]
    return {"lint": lint}


def _write_config(path: Path, base: dict, root: Path) -> None:
    data = dict(base)
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(root / "state" / "q.jsonl"),
        "queue_state": str(root / "state" / "s.json"),
        "queue_lock": str(root / "state" / "q.lock"),
        "metrics": str(root / "state" / "metrics.jsonl"),
        "quota_state": str(root / "state" / "quota.json"),
        "engine_state": str(root / "state" / "engine.yaml"),
        "worktrees_dir": str(root / "worktrees"),
    }
    data["scope_gate"] = {"max_files": 1, "max_lines": 1000}
    data["steps"] = {
        "lint_step": {"module": "x.y", "requires": ["lint"]},
        "scope_step": {"module": "x.y", "requires": ["scope_breadth"]},
        "repair": {"module": "guarded_probe_mods.repair_step"},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {})
    path.write_text(yaml.safe_dump(data))


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    mods = tmp_path / "mods" / "guarded_probe_mods"
    mods.mkdir(parents=True)
    (mods / "__init__.py").write_text("")
    (mods / "repair_step.py").write_text(_REPAIR_STEP)
    monkeypatch.syspath_prepend(str(tmp_path / "mods"))
    _write_config(tmp_config, yaml.safe_load(tmp_config.read_text()), tmp_path)
    for name in (
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_CALLER_STEP",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GHDAG_TASK_RECORDS",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _template(env: Path, name: str = "order.md") -> Path:
    path = env / name
    path.write_text("do the work for issue $issue_number\n")
    return path


def _reply(*statuses: str) -> str:
    return "".join(_block(s) for s in statuses)


def _vars(work: Path, issue: int) -> list[str]:
    return [
        f"issue_number={issue}",
        "base_branch=main",
        f"worktree_path={work}",
        "allow_paths=- lint_ok",
    ]


def _run(env: Path, reply: str, *, work: Path | None = None, issue: int = 1,
         requires_step: str | None = None, role: str = "review") -> int:
    tpl = _template(env)
    with engine.scripted_replies({f"{role}:{tpl.name}": reply}):
        return engine.run_guarded(
            role,
            str(tpl),
            _vars(work, issue) if work else [f"issue_number={issue}"],
            [_OK],
            _FAILED,
            cwd=str(work) if work else None,
            requires_step=requires_step,
        )


def test_success_reply_returns_zero_with_one_block(env, capsys):
    assert _run(env, _reply(_OK)) == 0

    out = capsys.readouterr().out
    assert engine.extract_status_values(out) == [_OK]
    assert out.count("```") == 2


@pytest.mark.parametrize(
    "reply",
    [
        "I did the work but forgot the block\n",
        _reply(_FAILED),
        _reply("OTHER_DONE"),
    ],
    ids=["no-block", "failed-block", "code-not-allowed"],
)
def test_rejected_reply_gives_failure_block_and_reason(env, capsys, reply):
    assert _run(env, reply) == 1

    out = capsys.readouterr().out
    assert engine.extract_status_values(out) == [_FAILED]
    assert "REASON:" in out


def test_main_run_guarded_rejects_reply_with_wrong_code(env, capsys):
    tpl = _template(env)
    with engine.scripted_replies({f"review:{tpl.name}": _reply("OTHER_DONE")}):
        rc = engine.main(
            ["run-guarded", "review", str(tpl), "--success", _OK,
             "--failure-status", _FAILED, "issue_number=1"]
        )

    out = capsys.readouterr().out
    assert rc == 1
    assert engine.extract_status_values(out) == [_FAILED]
    assert "REASON:" in out


def test_main_run_guarded_accepts_success_reply(env, capsys):
    tpl = _template(env)
    with engine.scripted_replies({f"review:{tpl.name}": _reply(_OK)}):
        rc = engine.main(
            ["run-guarded", "review", str(tpl), "--success", _OK,
             "--failure-status", _FAILED, "issue_number=1"]
        )

    assert rc == 0
    assert engine.extract_status_values(capsys.readouterr().out) == [_OK]


def test_pre_llm_gate_violation_stops_run_and_raises_andon(env, capsys):
    root = env
    _git(root, "init", "-q", "-b", "main")
    (root / "big").mkdir()
    for name in ("a.txt", "b.txt"):
        (root / "big" / name).write_text("x\n")
    _git(root, "add", "big")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", "init")
    work = _make_repo(root, {})
    issue = get_forge().issue_create("t", _SCOPE_BODY)

    # A success reply would make the run pass if the pre-LLM gate let it through.
    rc = _run(env, _reply(_OK), work=work, issue=issue, requires_step="scope_step")

    out = capsys.readouterr().out
    assert rc == 1
    assert engine.extract_status_values(out) == [_FAILED]
    records = [
        r
        for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(issue))
        if r is not None
    ]
    assert [r.kind for r in records] == ["decision"]
    assert records[0].step == "scope_step"


def test_gate_violation_fixed_after_run_returns_zero(env):
    work = _make_repo(env, _lint_checks(fix=True))
    issue = get_forge().issue_create("t", "body")

    rc = _run(env, _reply(_OK), work=work, issue=issue, requires_step="lint_step")

    assert rc == 0
    assert (work / "lint_ok").read_text() == "ok"


def test_gate_violation_nobody_can_fix_fails_the_run(env, capsys):
    work = _make_repo(env, _lint_checks(fix=False))
    issue = get_forge().issue_create("t", "body")

    rc = _run(env, _reply(_OK), work=work, issue=issue, requires_step="lint_step")

    assert rc != 0
    assert _block(_FAILED).strip() in capsys.readouterr().out


def test_unfixable_violation_raises_one_decision_andon_and_starts_no_repair(env, monkeypatch):
    from issuesmith.andon import from_comment

    work = _make_repo(env, _lint_checks(fix=False))
    issue = get_forge().issue_create("t", "body")
    probe = env / "repair_called"
    monkeypatch.setenv("REPAIR_PROBE", str(probe))

    rc = _run(env, _reply(_OK), work=work, issue=issue, requires_step="lint_step")

    assert rc != 0
    assert not probe.exists()
    records = [
        r
        for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(issue))
        if r is not None
    ]
    (andon,) = records
    assert andon.kind == "decision"
    assert andon.facts["trigger"] == "non_repairable"


@pytest.mark.parametrize(
    ("reply", "ahead", "gates_run", "rc"),
    [
        ("no block at all\n", True, True, 0),
        ("no block at all\n", False, False, 1),
        (_reply(_FAILED), True, False, 1),
    ],
    ids=["ahead-no-code", "not-ahead", "ahead-but-reported-failure"],
)
def test_commits_past_base_let_gates_decide_unless_reply_reports_failure(
    env, reply, ahead, gates_run, rc
):
    work = _make_repo(env, _lint_checks(fix=True))
    issue = get_forge().issue_create("t", "body")
    if ahead:
        (work / "change.txt").write_text("change\n")
        _git(work, "add", "change.txt")
        _git(work, "commit", "-q", "-m", "work")

    result = _run(env, reply, work=work, issue=issue, requires_step="lint_step")

    assert result == rc
    assert (work / "lint_ok").exists() is gates_run


def _stub_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """Put an ``sh`` stub named after the role's engine CLI first on PATH."""
    cli = ENGINE_SPECS[engine.resolve(role).engine].cli
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / cli
    stub.write_text("#!/bin/sh\nexit 3\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_failed_implementation_run_commits_work_but_not_runtime_state(
    env, tmp_path, monkeypatch
):
    work = _make_repo(env, {})
    _write_config(work / "issuesmith.yaml", yaml.safe_load(
        (env / "issuesmith.yaml").read_text()), work)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "config")
    monkeypatch.setenv(env_mod.CONFIG, str(work / "issuesmith.yaml"))
    reset_config_cache()
    (work / "state").mkdir()
    (work / "state" / "metrics.jsonl").write_text("{}\n")
    (work / "feature.txt").write_text("half done\n")
    head_before = _git(work, "rev-parse", "HEAD")
    _stub_engine(tmp_path, monkeypatch, "implementation")
    tpl = _template(env)

    rc = engine.run_guarded("implementation", str(tpl), ["issue_number=1"],
                            [_OK], _FAILED, cwd=str(work))

    assert rc == 1

    assert _git(work, "rev-parse", "HEAD") != head_before
    files = _git(work, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert "feature.txt" in files
    assert not [f for f in files if f.startswith("state/")]
