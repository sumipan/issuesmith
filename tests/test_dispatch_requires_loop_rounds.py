"""Remaining turns of the requires loop in ``issuesmith.ops.dispatch``.

Covered here: the auto-fix round limit that hands a violation to the repair
step; violations that cannot be repaired (environment failure, ``andon_when``,
base catch-up conflict) against the repairable side; the re-evaluation with the
``recheck`` gates when HEAD moved; the grouping note for test failures with one
exception type (known bug, xfail); step results through ``main`` (two-argument
``run``, failed requires, broken modules); merged review findings; malformed
``main`` input.

Already protected elsewhere: ``test_auto_fixable_violation_is_fixed_then_passes``
and ``test_unfixable_issue_input_violation_raises_decision_andon``
(``tests/test_dispatch_requires_outcomes.py``),
``test_repair_that_fixes_the_violation_leads_to_a_passing_reevaluation``
(``tests/test_dispatch_repair_rounds.py``),
``test_step_with_a_module_runs_in_python_and_passes_on_its_exit_code``
(``tests/test_dispatch_step_runners.py``) and the ``dispatch`` case of
``tests/test_cli_usage_errors.py``.

Only process boundaries are faked: the forge is the local one under
``tmp_path``, the target is a real git repository with a bare ``origin``, step
modules are written under ``tmp_path`` and the review engine CLI is an ``sh``
stand-in first on ``PATH``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith.andon import from_comment
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import get_config, reset_config_cache
from issuesmith.ops import dispatch

_PY = sys.executable
_REVIEW_CFG = {
    "role": "review",
    "template": "review.md",
    "success_status": "REVIEW_PASS",
    "failure_status": "REVIEW_FAILED",
}

_REPAIR_MOD = textwrap.dedent(
    """\
    import json, os, pathlib
    from issuesmith.contract import Andon, StepResult

    def run(ctx):
        probe = pathlib.Path(os.environ["PROBE_DIR"])
        if os.environ.get("REPAIR_RAISES_ANDON"):
            return StepResult(status="andon", andon=Andon(kind="broken", summary="repair gave up"))
        n = len(list(probe.glob("repair_*.json")))
        (probe / f"repair_{n}.json").write_text(json.dumps(ctx.repair_violations))
        return StepResult.done()
    """
)
_RAISING_GATE = textwrap.dedent(
    """\
    from issuesmith.gates import GateEntry

    class _Gate:
        def check(self, body, labels):
            raise RuntimeError("gate exploded")

    ENTRY = GateEntry(input_kind="worktree", build=lambda ctx: _Gate())
    """
)
_TWO_ARG_MOD = textwrap.dedent(
    """\
    from issuesmith.config import StepConfig
    from issuesmith.contract import StepResult

    def run(ctx, step):
        ok = isinstance(step, StepConfig)
        return StepResult.done(markers=["TWO_ARG_OK" if ok else "TWO_ARG_WRONG"])
    """
)
_DONE_MOD = textwrap.dedent(
    """\
    from issuesmith.contract import StepResult

    def run(ctx):
        return StepResult.done(markers=["NOT_REACHED_MARKER"])
    """
)

_TESTS_WITH_SAME_ERROR = (
    "import sys;"
    "open('report.xml', 'w').write('<testsuite>'"
    "'<testcase classname=\"t\" name=\"test_a\" file=\"new_test.py\"><failure message=\"ValueError: bad a\"/></testcase>'"
    "'<testcase classname=\"t\" name=\"test_b\" file=\"new_test.py\"><failure message=\"ValueError: bad b\"/></testcase>'"
    "'</testsuite>'); sys.exit(1)"
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _make_repo(root: Path, checks: dict) -> Path:
    origin = root / "origin.git"
    work = root / "target"
    work.mkdir()
    _git(root, "init", "-q", "--bare", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / ".issuesmith").mkdir()
    (work / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(checks))
    (work / "shared.txt").write_text("base\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    return work


def _counter(env: Path, name: str) -> str:
    return str(env / f"{name}.count")


def _bump(env: Path, name: str) -> str:
    """Python source that appends one line to the counter file *name*."""
    return f"open({_counter(env, name)!r}, 'a').write('x\\n')"


def _count(env: Path, name: str) -> int:
    path = Path(_counter(env, name))
    return len(path.read_text().split()) if path.exists() else 0


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    mods = tmp_path / "mods" / "loop_probe_mods"
    mods.mkdir(parents=True)
    (mods / "__init__.py").write_text("")
    (mods / "repair_step.py").write_text(_REPAIR_MOD)
    (mods / "raising_gate.py").write_text(_RAISING_GATE)
    (mods / "two_arg.py").write_text(_TWO_ARG_MOD)
    (mods / "done.py").write_text(_DONE_MOD)
    (mods / "no_run.py").write_text("VALUE = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path / "mods"))
    probe = tmp_path / "probe"
    probe.mkdir()
    monkeypatch.setenv("PROBE_DIR", str(probe))
    (tmp_path / "tpl").mkdir()
    (tmp_path / "tpl" / "review.md").write_text("review the change\n")

    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue" / "q.jsonl"),
        "queue_state": str(tmp_path / "queue" / "s.json"),
        "queue_lock": str(tmp_path / "queue" / "q.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "quota_state": str(tmp_path / "queue" / "quota.json"),
        "engine_state": str(tmp_path / "queue" / "engine.yaml"),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "template_dir": str(tmp_path / "tpl"),
    }
    done = "loop_probe_mods.done"
    data["steps"] = {
        "lint_step": {"module": "x.y", "requires": ["lint"], "repair": {"max": 3}},
        "tests_step": {"module": "x.y", "requires": ["tests"]},
        "andon_step": {
            "module": "x.y",
            "requires": ["lint"],
            "andon_when": ["lint.command_failure"],
        },
        "base_step": {"module": "x.y", "requires": ["base_freshness"]},
        "recheck_step": {"module": "x.y", "requires": ["lint"], "recheck": ["tests"]},
        "review": {"module": "x.y", "requires": ["review"], "review": _REVIEW_CFG},
        "two_arg_step": {"module": "loop_probe_mods.two_arg", "requires": []},
        "requires_step": {
            "module": done,
            "requires": ["lint"],
            "andon_when": ["lint.command_failure"],
        },
        "import_step": {"module": "loop_probe_mods.missing_module", "requires": []},
        "no_run_step": {"module": "loop_probe_mods.no_run", "requires": []},
        "bad_gate_step": {"module": "x.y", "requires": ["lint"]},
        "raising_gate_step": {"module": "x.y", "requires": ["loop_probe_mods.raising_gate:ENTRY"]},
        "lint_check": {"check_of": "lint_step", "requires": ["lint"]},
        "no_module_step": {"requires": []},
        "repair": {"module": "loop_probe_mods.repair_step"},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {})
    for name, step in data["steps"].items():
        if step.get("requires"):
            step["input_kind"] = "worktree"
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ISSUESMITH_REPAIR_ACTIVE", raising=False)
    reset_config_cache()
    yield tmp_path
    reset_config_cache()


def _setup(env: Path, checks: dict, **extra: str) -> tuple[Path, int, dict]:
    work = _make_repo(env, checks)
    issue = get_forge().issue_create("t", "body")
    ctx = {
        "issue_number": str(issue),
        "base_branch": "main",
        "worktree_path": str(work),
        "allow_paths": "- new_test.py",
        **extra,
    }
    return work, issue, ctx


def _run(step: str, ctx: dict) -> int | None:
    return dispatch.run_requires_loop(get_config().steps[step], step, ctx)


def _repairs(env: Path) -> list[str]:
    files = sorted((env / "probe").glob("repair_*.json"))
    return [json.loads(p.read_text()) for p in files]


def _andons(issue: int):
    comments = get_forge().get_issue_comments(issue)
    return [r for r in (from_comment(c["body"]) for c in comments) if r is not None]


# 1: auto-fix round limit


def test_auto_fix_that_never_settles_goes_to_repair_after_the_round_limit(env):
    # lint fails on its odd runs: the evaluation fails, the re-check inside the fix passes.
    lint = (
        f"{_bump(env, 'lint')};"
        f"import sys; sys.exit(_n % 2 if (_n := len(open({_counter(env, 'lint')!r}).read().split())) else 0)"
    )
    work, issue, ctx = _setup(
        env,
        {"lint": {"command": [_PY, "-c", lint], "fix_command": [_PY, "-c", _bump(env, "fix")]}},
    )

    rc = _run("lint_step", ctx)

    assert rc is None
    assert _count(env, "fix") == dispatch.MAX_AUTO_FIX_ROUNDS
    (violations,) = _repairs(env)
    assert "lint." in violations
    assert _andons(issue) == []


def test_repair_step_that_raises_an_andon_stops_the_loop_with_its_exit_code(
    env, monkeypatch
):
    monkeypatch.setenv("REPAIR_RAISES_ANDON", "1")
    _, issue, ctx = _setup(env, {"lint": {"command": [_PY, "-c", "import sys; sys.exit(1)"]}})

    rc = _run("lint_step", ctx)

    assert rc == 1
    assert _repairs(env) == []
    assert [a.kind for a in _andons(issue)] == ["broken"]


def test_gate_that_raises_stops_the_loop_with_a_broken_andon_and_no_repair(env):
    _, issue, ctx = _setup(env, {})

    rc = _run("raising_gate_step", ctx)

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "broken"
    assert "gate exploded" in andon.summary
    assert _repairs(env) == []


# 2: non-repairable against repairable


def test_interrupted_tests_raise_blocked_andon_without_repair(env):
    _, issue, ctx = _setup(env, {"test": {"command": [_PY, "-c", "import sys; sys.exit(143)"]}})

    rc = _run("tests_step", ctx)

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "blocked"
    assert andon.rule_id == "tests.interrupted"
    assert andon.options == ["resume_from_tests_step"]
    assert _repairs(env) == []


def test_rule_in_andon_when_raises_decision_andon_without_repair(env):
    _, issue, ctx = _setup(env, {"lint": {"command": [_PY, "-c", "import sys; sys.exit(1)"]}})

    rc = _run("andon_step", ctx)

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "decision"
    assert andon.facts["trigger"] == "non_repairable"
    assert _repairs(env) == []


def test_same_violation_without_andon_when_goes_to_repair(env):
    _, issue, ctx = _setup(env, {"lint": {"command": [_PY, "-c", "import sys; sys.exit(1)"]}})

    rc = _run("lint_step", ctx)

    assert rc == 1
    assert len(_repairs(env)) == 1
    (andon,) = _andons(issue)
    assert andon.facts["trigger"] == "repair_oscillation"


def test_base_rebase_conflict_raises_decision_andon_with_resume_option(env):
    work, issue, ctx = _setup(env, {})
    _git(work, "checkout", "-q", "-b", "feat/work")
    (work / "shared.txt").write_text("feature\n")
    _git(work, "commit", "-qam", "feature edit")
    _git(work, "checkout", "-q", "main")
    (work / "shared.txt").write_text("main\n")
    _git(work, "commit", "-qam", "main edit")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "feat/work")
    _git(work, "fetch", "-q", "origin")

    rc = _run("base_step", ctx)

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "decision"
    assert andon.rule_id == "base_freshness.rebase_conflict"
    assert andon.options[0] == "resume_from_base_step"
    assert _repairs(env) == []


def test_behind_base_is_waived_at_the_auto_fix_round_limit(env):
    work, _, ctx = _setup(env, {})
    _git(work, "checkout", "-q", "-b", "feat/work")
    (work / "feature.txt").write_text("feature\n")
    _git(work, "add", "feature.txt")
    _git(work, "commit", "-qm", "feature")
    _git(work, "checkout", "-q", "main")
    (work / "shared.txt").write_text("main\n")
    _git(work, "commit", "-qam", "main moves on")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "feat/work")
    _git(work, "fetch", "-q", "origin")
    head = _git(work, "rev-parse", "HEAD")
    cfg = get_config().steps["base_step"]

    rc = dispatch.run_requires_loop(
        cfg, "base_step", ctx, auto_fix_round=dispatch.MAX_AUTO_FIX_ROUNDS
    )

    assert rc is None
    assert _git(work, "rev-parse", "HEAD") == head
    assert _repairs(env) == []


# 3: HEAD moves during evaluation


def _lint_that_commits(env: Path) -> str:
    return (
        "import pathlib, subprocess;"
        f"{_bump(env, 'lint')};"
        "p = pathlib.Path('moved.txt');"
        "(not p.exists()) and ("
        "p.write_text('x'),"
        "subprocess.run(['git', 'add', 'moved.txt'], check=True),"
        "subprocess.run(['git', 'commit', '-q', '-m', 'move head'], check=True))"
    )


def test_head_move_during_evaluation_reruns_with_the_recheck_gates(env):
    checks = {
        "lint": {"command": [_PY, "-c", _lint_that_commits(env)]},
        "test": {"command": [_PY, "-c", _bump(env, "tests")]},
    }
    _, _, ctx = _setup(env, checks)

    assert _run("recheck_step", ctx) is None

    assert _count(env, "lint") == 1
    assert _count(env, "tests") == 1


def test_recheck_gates_do_not_run_when_head_stays(env):
    checks = {
        "lint": {"command": [_PY, "-c", _bump(env, "lint")]},
        "test": {"command": [_PY, "-c", _bump(env, "tests")]},
    }
    _, _, ctx = _setup(env, checks)

    assert _run("recheck_step", ctx) is None

    assert _count(env, "lint") == 1
    assert _count(env, "tests") == 0


# 4: grouping note (known bug)


@pytest.mark.xfail(
    strict=True,
    reason="_group_note counts only rule_id tests.pytest_failure, but the tests gate emits "
    "tests.junit_failure with the test id as the message, so the note never appears",
)
def test_failures_with_one_exception_type_get_a_grouping_note(env):
    checks = {
        "test": {
            "command": [_PY, "-c", _TESTS_WITH_SAME_ERROR],
            "report": "junit",
            "report_path": "report.xml",
        }
    }
    _, _, ctx = _setup(env, checks)

    _run("tests_step", ctx)

    (violations,) = _repairs(env)[:1]
    assert "t::test_a" in violations and "t::test_b" in violations
    assert "share the same root cause (ValueError)" in violations


# 5: step results through main


def test_two_argument_run_gets_the_step_config_and_prints_its_marker(env, capsys):
    rc = dispatch.main(["two_arg_step", "issue_number=1"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "TWO_ARG_OK" in out
    assert "TWO_ARG_WRONG" not in out


def test_step_whose_requires_fail_without_repair_returns_one_and_prints_no_marker(
    env, capsys
):
    _, issue, ctx = _setup(env, {"lint": {"command": [_PY, "-c", "import sys; sys.exit(1)"]}})
    args = [f"{k}={v}" for k, v in ctx.items()]

    rc = dispatch.main(["requires_step", *args])

    assert rc == 1
    assert "NOT_REACHED_MARKER" not in capsys.readouterr().out
    assert len(_andons(issue)) == 1


def test_check_step_without_a_module_is_evaluated_by_main_and_passes(env):
    _, _, ctx = _setup(env, {"lint": {"command": [_PY, "-c", "pass"]}})
    args = [f"{k}={v}" for k, v in ctx.items()]

    assert dispatch.main(["lint_check", *args]) == 0
    assert _repairs(env) == []


@pytest.mark.parametrize(
    ("step", "rule_id"),
    [
        ("import_step", "step.module_import_failed"),
        ("no_run_step", "step.module_no_run"),
        ("no_module_step", "step.no_module"),
    ],
)
def test_broken_step_module_returns_one_with_a_broken_andon(env, step, rule_id):
    issue = get_forge().issue_create("t", "body")

    rc = dispatch.main([step, f"issue_number={issue}"])

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "broken"
    assert andon.rule_id == rule_id


def test_requires_gate_that_cannot_be_built_raises_broken_andon(env):
    _, issue, ctx = _setup(env, {"lint": {"command": "not a list"}})

    rc = _run("bad_gate_step", ctx)

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.kind == "broken"
    assert andon.facts["trigger"] == "gate_error"


# 6: merged review findings


def _failed_block(*problems: str) -> str:
    items = "".join(f"  - '{p}'\n" for p in problems)
    return f"```ghdag\nstatus: failed\ncode: REVIEW\nproblems:\n{items}```\n"


def _pass_block() -> str:
    sink = io.StringIO()
    engine.emit_pipeline_reply("REVIEW_PASS", sink=sink)
    return sink.getvalue()


def _stub_review_engine(env: Path, monkeypatch, *replies: str) -> None:
    """``sh`` stand-in for the review engine CLI; reply *n* is printed on call *n*."""
    cli = ENGINE_SPECS[engine.resolve("review").engine].cli
    bindir = env / "bin"
    bindir.mkdir()
    for n, reply in enumerate(replies, start=1):
        (env / f"reply{n}.json").write_text(
            json.dumps({"type": "result", "result": reply}) + "\n"
        )
    stub = bindir / cli
    stub.write_text(
        "#!/bin/sh\n"
        f"n=$(cat '{env}/calls' 2>/dev/null || echo 0); n=$((n + 1)); echo $n > '{env}/calls'\n"
        f"cat '{env}/reply'$n'.json'\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_earlier_and_current_review_findings_are_merged_in_first_seen_order(
    env, monkeypatch
):
    _stub_review_engine(env, monkeypatch, _failed_block("B", "C"), _pass_block())
    _, issue, ctx = _setup(env, {}, previous_findings="- A\n- B")

    rc = _run("review", ctx)

    assert rc is None
    assert len(_repairs(env)) == 1
    expected = get_config().language.message(
        "review.passed_rereview", step="review", findings="- A\n- B\n- C"
    )
    assert [c["body"] for c in get_forge().get_issue_comments(issue)] == [expected]


# 7: malformed input to main


def test_context_argument_without_equals_sign_is_an_invalid_value(env, capsys):
    rc = dispatch.main(["lint_step", "no_equals_sign"])

    assert rc == ERROR_EXIT["INVALID_VALUE"]
    err = capsys.readouterr().err
    assert "INVALID_VALUE" in err
    assert "no_equals_sign" in err


def test_repair_step_started_while_repair_is_active_is_a_broken_andon(env, monkeypatch):
    issue = get_forge().issue_create("t", "body")
    monkeypatch.setenv("ISSUESMITH_REPAIR_ACTIVE", "1")

    rc = dispatch.main(["repair", f"issue_number={issue}"])

    assert rc == 1
    (andon,) = _andons(issue)
    assert andon.rule_id == "step.repair_reentered"
    assert _repairs(env) == []


def test_unquoted_finding_with_hash_reaches_repair_whole(env, monkeypatch):
    item = "a.py: step 7, the grep for Issue #123 criterion 3 is wrong"
    reply = f"```ghdag\nstatus: failed\ncode: REVIEW\nproblems:\n  - {item}\n```\n"
    _stub_review_engine(env, monkeypatch, reply, _pass_block())
    _, _issue, ctx = _setup(env, {})

    _run("review", ctx)

    (repair,) = _repairs(env)
    assert item in json.dumps(repair)
