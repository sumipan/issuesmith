"""Repair rounds of ``run_requires_loop`` in ``issuesmith.ops.dispatch``.

Covered here: a repair that fixes the violation leads to a new evaluation and
the step passes; an unchanged violation after a repair, or a repair that undoes
an earlier repair, stops the repairs with an andon; the repair limit raises an
andon and the history of earlier repairs reaches later repairs; a flaky test
found by the tests gate is recorded; the Issue body is read again from the
forge on every evaluation, and the body in the context is used when that read
fails.

Already protected elsewhere: the automatic fix path and the non-repairable
path (``tests/test_dispatch_requires_outcomes.py``) and the re-entry guard of
the repair step (``tests/test_repair_reentry.py``).

Only process boundaries are faked. The forge is the local one under
``tmp_path``, the target is a real git repository with a bare ``origin``, and
the repair step is a small module written under ``tmp_path``. It records what
it got and runs the commands of a plan file, so no engine is called.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import from_comment
from issuesmith.config import get_config, reset_config_cache
from issuesmith.ops import dispatch

_PY = sys.executable

_REPAIR_STEP = textwrap.dedent(
    """\
    import json, os, pathlib, subprocess
    from issuesmith.contract import StepResult

    def run(ctx):
        probe = pathlib.Path(os.environ["PROBE_DIR"])
        n = len(list(probe.glob("round_*.json")))
        (probe / f"round_{n}.json").write_text(json.dumps({"history": ctx.repair_history}))
        plan = json.loads((probe / "plan.json").read_text())
        for argv in plan[min(n, len(plan) - 1)]:
            subprocess.run(argv, cwd=ctx.worktree_path or None, check=True)
        return StepResult.done()
    """
)
_BODY_GATE = textwrap.dedent(
    """\
    from issuesmith.gate_registry import Violation
    from issuesmith.gates import GateEntry

    class _Gate:
        def check(self, body, labels):
            if "FIXED" in body:
                return []
            return [Violation("body_probe.missing", "fail", "marker missing", None, False, None)]

    ENTRY = GateEntry(input_kind="worktree", build=lambda ctx: _Gate())
    """
)

_LINT_FAILS_UNTIL_FIXED = (
    "import pathlib, sys; sys.exit(0 if pathlib.Path('lint_ok').exists() else 1)"
)
_COMMIT_LINT_OK = (
    "import pathlib, subprocess;"
    "pathlib.Path('lint_ok').write_text('ok');"
    "subprocess.run(['git', 'add', 'lint_ok'], check=True);"
    "subprocess.run(['git', 'commit', '-q', '-m', 'fix lint'], check=True)"
)
_LINT_PRINTS_STATE = (
    "import pathlib, sys;"
    "p = pathlib.Path('state.txt');"
    "s = p.read_text() if p.exists() else 'a';"
    "print('state', s); sys.exit(1)"
)


def _write_state(value: str) -> list[str]:
    return [
        _PY,
        "-c",
        "import pathlib, subprocess;"
        f"pathlib.Path('state.txt').write_text({value!r});"
        "subprocess.run(['git', 'add', 'state.txt'], check=True);"
        "subprocess.run(['git', 'commit', '-q', '-m', 'state'], check=True)",
    ]


_LINT_PRINTS_COUNT = (
    "import pathlib, sys;"
    "p = pathlib.Path('count.txt');"
    "print('round', p.read_text() if p.exists() else '0'); sys.exit(1)"
)
_BUMP_COUNT = (
    "import pathlib;"
    "p = pathlib.Path('count.txt');"
    "p.write_text(str(int(p.read_text() if p.exists() else 0) + 1))"
)
_FLAKY_TESTS = textwrap.dedent(
    """\
    import os, sys
    rerun = "ISSUESMITH_FAILED_JUNIT_CASES" in os.environ
    failure = "" if rerun else '<failure message="boom"/>'
    open('report.xml', 'w').write(
        '<testsuite><testcase classname="t" name="test_a" file="test_a.py">'
        + failure + '</testcase></testsuite>'
    )
    sys.exit(0 if rerun else 1)
    """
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
    (work / "test_a.py").write_text("def test_a():\n    pass\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    return work


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    mods = tmp_path / "mods" / "repair_probe_mods"
    mods.mkdir(parents=True)
    (mods / "__init__.py").write_text("")
    (mods / "repair_step.py").write_text(_REPAIR_STEP)
    (mods / "body_gate.py").write_text(_BODY_GATE)
    monkeypatch.syspath_prepend(str(tmp_path / "mods"))
    probe = tmp_path / "probe"
    probe.mkdir()
    monkeypatch.setenv("PROBE_DIR", str(probe))

    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue" / "q.jsonl"),
        "queue_state": str(tmp_path / "queue" / "s.json"),
        "queue_lock": str(tmp_path / "queue" / "q.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "worktrees_dir": str(tmp_path / "worktrees"),
    }
    data["steps"] = {
        "lint_step": {"module": "x.y", "requires": ["lint"], "repair": {"max": 3}},
        "tests_step": {"module": "x.y", "requires": ["tests"]},
        "body_step": {
            "module": "x.y",
            "requires": ["repair_probe_mods.body_gate:ENTRY"],
            "repair": {"max": 2},
        },
        "repair": {"module": "repair_probe_mods.repair_step"},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {})
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _plan(env: Path, *rounds: list[list[str]]) -> None:
    (env / "probe" / "plan.json").write_text(json.dumps(rounds))


def _rounds(env: Path) -> list[dict]:
    files = sorted((env / "probe").glob("round_*.json"), key=lambda p: int(p.stem[6:]))
    return [json.loads(p.read_text()) for p in files]


def _lint_work(env: Path, command: str) -> tuple[Path, int, dict]:
    work = _make_repo(env, {"lint": {"command": [_PY, "-c", command]}})
    issue = get_forge().issue_create("t", "body")
    context = {
        "issue_number": str(issue),
        "base_branch": "main",
        "worktree_path": str(work),
        "allow_paths": "- lint_ok",
    }
    return work, issue, context


def _andons(issue: int):
    comments = get_forge().get_issue_comments(issue)
    return [r for r in (from_comment(c["body"]) for c in comments) if r is not None]


def test_repair_that_fixes_the_violation_leads_to_a_passing_reevaluation(env):
    work, issue, ctx = _lint_work(env, _LINT_FAILS_UNTIL_FIXED)
    _plan(env, [[_PY, "-c", _COMMIT_LINT_OK]])

    rc = dispatch.run_requires_loop(get_config().steps["lint_step"], "lint_step", ctx)

    assert rc is None
    assert len(_rounds(env)) == 1
    assert (work / "lint_ok").exists()
    assert _andons(issue) == []


def test_same_violation_after_a_repair_raises_oscillation_andon(env):
    _, issue, ctx = _lint_work(env, _LINT_FAILS_UNTIL_FIXED)
    _plan(env, [[_PY, "-c", "pass"]])

    rc = dispatch.run_requires_loop(get_config().steps["lint_step"], "lint_step", ctx)

    assert rc == 1
    assert len(_rounds(env)) == 1
    (andon,) = _andons(issue)
    assert andon.kind == "decision"
    assert andon.facts["trigger"] == "repair_oscillation"
    assert andon.rule_id == "repair.oscillation"
    assert andon.facts["rule_ids"]


def test_repair_that_reverts_an_earlier_repair_raises_oscillation_andon(env):
    work, issue, ctx = _lint_work(env, _LINT_PRINTS_STATE)
    _plan(env, [_write_state("b")], [_write_state("a")])

    rc = dispatch.run_requires_loop(get_config().steps["lint_step"], "lint_step", ctx)

    assert rc == 1
    assert len(_rounds(env)) == 2
    (andon,) = _andons(issue)
    assert andon.facts["trigger"] == "repair_oscillation"
    assert "reverted repair 1" in andon.summary


def test_repair_limit_raises_andon_and_history_reaches_later_repairs(env):
    _, issue, ctx = _lint_work(env, _LINT_PRINTS_COUNT)
    _plan(env, [[_PY, "-c", _BUMP_COUNT]])

    rc = dispatch.run_requires_loop(get_config().steps["lint_step"], "lint_step", ctx)

    assert rc == 1
    first, second, third = _rounds(env)
    assert first["history"] == ""
    assert "### Repair 1" in second["history"]
    assert "round 0" in second["history"]
    assert "### Repair 2" not in second["history"]
    assert "### Repair 1" in third["history"]
    assert "### Repair 2" in third["history"]
    (andon,) = _andons(issue)
    assert andon.kind == "decision"
    assert andon.facts["trigger"] == "repair_limit"
    assert andon.facts["repairs"] == get_config().steps["lint_step"].repair.max


def test_flaky_test_found_by_tests_gate_is_recorded_and_does_not_block(env):
    work = _make_repo(
        env,
        {
            "test": {
                "command": [_PY, "-c", _FLAKY_TESTS],
                "report": "junit",
                "report_path": "report.xml",
            }
        },
    )
    issue = get_forge().issue_create("t", "body")
    ctx = {
        "issue_number": str(issue),
        "base_branch": "main",
        "worktree_path": str(work),
        "allow_paths": "- lint_ok",
        "target_repo": "example/target",
    }

    rc = dispatch.run_requires_loop(get_config().steps["tests_step"], "tests_step", ctx)

    assert rc is None
    recorded = [i for i in get_forge().list_all_issues("open") if i["number"] != issue]
    assert len(recorded) == 1
    assert "t::test_a" in recorded[0]["body"]


def test_issue_body_is_read_again_from_the_forge_on_every_evaluation(env):
    issue = get_forge().issue_create("t", "no marker yet")
    edit = f"from ghdag.forge import get_forge; get_forge().issue_update({issue}, body='FIXED')"
    _plan(env, [[_PY, "-c", edit]])
    ctx = {"issue_number": str(issue), "issue_body": "no marker yet"}

    rc = dispatch.run_requires_loop(get_config().steps["body_step"], "body_step", ctx)

    assert rc is None
    assert len(_rounds(env)) == 1


def test_context_body_is_used_when_the_forge_has_no_such_issue(env):
    ctx = {"issue_number": "4242", "issue_body": "FIXED"}

    rc = dispatch.run_requires_loop(get_config().steps["body_step"], "body_step", ctx)

    assert rc is None
    assert _rounds(env) == []
