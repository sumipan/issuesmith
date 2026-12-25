"""Tests for ``lines.develop.repair.run`` that depend on git state after the run.

Real git repositories under ``tmp_path``: a bare ``origin``, a clone as worktree and
the ``LocalForge`` under ``tmp_path``. The engine CLI of the implementation role is a
``sh`` script on ``PATH`` that runs git in its working directory and prints one JSON
``result`` line. Replies without an engine process come from ``scripted_replies``.

Covered: git facts after an unreadable reply (done, dirty worktree, HEAD not moved),
history rebuild (new tree and same tree), an engine failure reply and the missing
violations and missing template andons.

Left out: the repair push path (``repair.push``, partly covered by
``test_repair_base_catch_up.py``) and git failures inside ``_restore_history`` and
``_repair_facts``, because a stand-in engine cannot make ``git rev-parse`` or
``git commit-tree`` fail after the run.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith.config import StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import repair

_PATH = "".join(("P", "ATH"))
_KEY = "implementation:repair.md"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _identity(repo: Path) -> None:
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")


def _commit(repo: Path, name: str, text: str, msg: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg)


def _block(status: str) -> str:
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch):
    data = yaml.safe_load(tmp_config.read_text())
    templates = tmp_path / "prompts"
    templates.mkdir()
    (templates / "repair.md").write_text("repair $issue_number\n")
    state = tmp_path / "state"
    data["paths"] = {
        **data["paths"],
        "template_dir": str(templates),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "queue": str(state / "q.jsonl"),
        "queue_state": str(state / "s.json"),
        "queue_lock": str(state / "q.lock"),
        "metrics": str(state / "metrics.jsonl"),
        "quota_state": str(state / "quota.json"),
        "engine_state": str(state / "engine.yaml"),
    }
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for name in (
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_CALLER_STEP",
        "ISSUESMITH_REPAIR_ACTIVE",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


@pytest.fixture
def worktree(env) -> Path:
    """Clone of a bare origin on branch ``issue-1`` with one commit past ``main``."""
    origin = env / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    seed = env / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _identity(seed)
    _git(seed, "checkout", "-q", "-B", "main")
    _commit(seed, "shared.txt", "base\n", "base")
    _git(seed, "push", "-q", "origin", "main")
    wt = env / "wt"
    subprocess.run(["git", "clone", "-q", str(origin), str(wt)], check=True, capture_output=True)
    _identity(wt)
    _git(wt, "checkout", "-q", "-b", "issue-1")
    _commit(wt, "own.txt", "own\n", "own")
    return wt


def _stand_in(env: Path, monkeypatch, git_work: str, reply: str = "no block here") -> None:
    """Stub CLI of the implementation engine; ``git_work`` runs on its first call only."""
    cli = ENGINE_SPECS[engine.resolve("implementation").engine].cli
    bindir = env / "bin"
    bindir.mkdir()
    reply_file = env / "reply.json"
    reply_file.write_text(json.dumps({"type": "result", "result": reply}) + "\n")
    marker = env / "stub-ran"
    stub = bindir / cli
    stub.write_text(
        "#!/bin/sh\n"
        "cat > /dev/null\n"
        f"if [ ! -e '{marker}' ]; then\n"
        f"  touch '{marker}'\n"
        f"  {git_work}\n"
        "fi\n"
        f"cat '{reply_file}'\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(_PATH, f"{bindir}{os.pathsep}{os.environ[_PATH]}")


def _ctx(wt: Path, violations: str = "- X: broken") -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(wt),
        source="t",
        workflow_name="w",
        repair_violations=violations,
        repair_step_origin="verify",
        worktree_path=str(wt),
        branch="issue-1",
    )


def _step() -> StepConfig:
    return get_config().steps["repair"]


# --- R1: git facts after an unreadable reply ------------------------------


def test_unreadable_reply_with_new_clean_commit_is_done(env, worktree, monkeypatch):
    _stand_in(
        env,
        monkeypatch,
        "echo fix > fix.txt; git add fix.txt; git commit -q -m fix",
    )
    pre = _git(worktree, "rev-parse", "HEAD")

    result = repair.run(_ctx(worktree), _step())

    assert result.status == "done"
    assert _git(worktree, "rev-parse", "HEAD~1") == pre


def test_unreadable_reply_with_new_commit_and_dirty_worktree_gives_up(
    env, worktree, monkeypatch
):
    _stand_in(
        env,
        monkeypatch,
        "echo fix > fix.txt; git add fix.txt; git commit -q -m fix; echo x > stray.txt",
    )

    result = repair.run(_ctx(worktree), _step())

    assert result.status == "andon"
    assert result.andon.rule_id == "repair.gave_up"
    assert result.andon.summary.startswith("repair reply unreadable in step verify")


def test_unreadable_reply_without_new_commit_gives_up(env, worktree):
    with engine.scripted_replies({_KEY: "I looked but changed nothing\n"}):
        result = repair.run(_ctx(worktree), _step())

    assert result.status == "andon"
    assert result.andon.rule_id == "repair.gave_up"
    assert result.andon.summary.startswith("repair reply unreadable in step verify")


# --- R2: history rebuild ---------------------------------------------------


def test_rewritten_history_is_rebuilt_on_previous_head(env, worktree, monkeypatch):
    pre = _git(worktree, "rev-parse", "HEAD")
    _stand_in(
        env,
        monkeypatch,
        "git reset -q --hard HEAD~1; echo rewritten > own.txt; git add own.txt; "
        "git commit -q -m rewritten-commit",
        reply=_block("REPAIR_DONE"),
    )

    result = repair.run(_ctx(worktree), _step())

    assert result.status == "done"
    assert _git(worktree, "rev-parse", "HEAD~1") == pre
    assert _git(worktree, "rev-list", "--count", f"{pre}..HEAD") == "1"
    assert _git(worktree, "show", "HEAD:own.txt") == "rewritten"
    assert (worktree / "own.txt").read_text() == "rewritten\n"
    assert _git(worktree, "log", "-1", "--format=%s") == "rewritten-commit"
    assert _git(worktree, "status", "--porcelain") == ""


def test_rewritten_history_with_same_tree_goes_back_to_previous_head(
    env, worktree, monkeypatch
):
    pre = _git(worktree, "rev-parse", "HEAD")
    _stand_in(
        env,
        monkeypatch,
        "git reset -q --soft HEAD~1; git commit -q -m other-message",
        reply=_block("REPAIR_DONE"),
    )

    result = repair.run(_ctx(worktree), _step())

    assert result.status == "done"
    assert _git(worktree, "rev-parse", "HEAD") == pre
    assert _git(worktree, "log", "-1", "--format=%s") == "own"


# --- R3: engine failure reply ----------------------------------------------


def test_engine_failure_reply_gives_process_failed_andon(env, worktree):
    reply = "ENGINE_FAILURE: engine_timeout\n"
    with engine.scripted_replies({_KEY: reply}):
        result = repair.run(_ctx(worktree), _step())

    assert result.status == "andon"
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "engine.process_failed"
    assert "ENGINE_FAILURE: engine_timeout" in result.andon.summary


# --- R4: missing violations and template -----------------------------------


def test_empty_violations_give_no_violations_andon(env, worktree):
    result = repair.run(_ctx(worktree, violations="  \n"), _step())

    assert result.status == "andon"
    assert result.andon.rule_id == "repair.no_violations"


def test_step_without_template_gives_no_template_andon(env, worktree):
    result = repair.run(_ctx(worktree), StepConfig())

    assert result.status == "andon"
    assert result.andon.rule_id == "repair.no_template"
