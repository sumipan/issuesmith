"""``run_guarded_output`` in ``issuesmith.engine``.

Covered: reply checking and the WIP commit that keeps interrupted work.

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
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith import env as env_mod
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
        "repair": {"module": "guarded_probe_mods.repair_step"},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(
                _name, {"module": "issuesmith.lines.develop.implement"}
            )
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
         role: str = "review") -> int:
    tpl = _template(env)
    with engine.scripted_replies({f"{role}:{tpl.name}": reply}):
        rc, _stdout = engine.run_guarded_output(
            role,
            str(tpl),
            _vars(work, issue) if work else [f"issue_number={issue}"],
            [_OK],
            _FAILED,
            cwd=str(work) if work else None,
        )
    return rc


def test_success_reply_returns_zero_with_one_block(env):
    tpl = _template(env)
    with engine.scripted_replies({f"review:{tpl.name}": _reply(_OK)}):
        rc, stdout = engine.run_guarded_output(
            "review", str(tpl), ["issue_number=1"], [_OK], _FAILED
        )

    assert rc == 0
    assert engine.extract_status_values(stdout) == [_OK]
    assert stdout.count("```") == 2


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

    out = capsys.readouterr().err
    assert engine.extract_status_values(out) == [_FAILED]
    assert "REASON:" in out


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

    rc, _stdout = engine.run_guarded_output(
        "implementation", str(tpl), ["issue_number=1"], [_OK], _FAILED, cwd=str(work)
    )

    assert rc == 1

    assert _git(work, "rev-parse", "HEAD") != head_before
    files = _git(work, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert "feature.txt" in files
    assert not [f for f in files if f.startswith("state/")]
