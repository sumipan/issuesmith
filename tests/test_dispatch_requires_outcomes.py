"""Outcomes of ``run_requires_loop`` in ``issuesmith.ops.dispatch``.

Covered: every gate passes, a violation is fixed by the declared ``fix_command``,
a violation nobody can fix becomes a ``decision`` andon, and failures already
present on the base branch are printed as a machine-readable block.

Not covered: counting added and removed diff lines per path and content. That
code (``_diff_line_changes``) is only reachable from the LLM repair step of
``run_requires_loop``, which needs an engine call. These tests use only gates
that need no repair.

Only process boundaries are faked: the forge is the local one under ``tmp_path``
and the target repository is a real git repository with a bare ``origin``.
"""

from __future__ import annotations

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
from issuesmith.preexisting_failures import parse_blocks

_PY = sys.executable

_FIX_SCRIPT = (
    "import pathlib, subprocess;"
    "pathlib.Path('lint_ok').write_text('ok');"
    "subprocess.run(['git', 'add', 'lint_ok'], check=True);"
    "subprocess.run(['git', 'commit', '-q', '-m', 'fix lint'], check=True)"
)
_LINT_SCRIPT = (
    "import pathlib, sys; sys.exit(0 if pathlib.Path('lint_ok').exists() else 1)"
)
_TESTS_SCRIPT = textwrap.dedent(
    """\
    import sys
    report = (
        '<testsuite><testcase classname="t" name="test_a" file="test_a.py">'
        '<failure message="boom"/></testcase></testsuite>'
    )
    open('report.xml', 'w').write(report)
    sys.exit(1)
    """
)
_DESIGN_BODY = "just prose, no yaml contract and no sections\n"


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
    (work / "test_a.py").write_text("def test_a():\n    pass\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    return work


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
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
        "lint_step": {"module": "x.y", "requires": ["lint"]},
        "tests_step": {"module": "x.y", "requires": ["tests"]},
        "design_step": {"module": "x.y", "requires": ["design_lint"]},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {})
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _context(work: Path, issue: int) -> dict[str, str]:
    return {
        "issue_number": str(issue),
        "base_branch": "main",
        "worktree_path": str(work),
        "allow_paths": "- lint_ok",
    }


def _setup(env: Path, *, lint: dict | None = None, test: dict | None = None,
           body: str = "body") -> tuple[Path, int]:
    checks: dict = {}
    if lint is not None:
        checks["lint"] = lint
    if test is not None:
        checks["test"] = test
    work = _make_repo(env, checks)
    issue = get_forge().issue_create("t", body)
    return work, issue


def _lint_checks(*, fix: bool) -> dict:
    lint: dict = {"command": [_PY, "-c", _LINT_SCRIPT]}
    if fix:
        lint["fix_command"] = [_PY, "-c", _FIX_SCRIPT]
    return lint


def test_all_gates_pass_returns_none(env):
    work, issue = _setup(env, lint={"command": [_PY, "-c", "pass"]})
    cfg = get_config().steps["lint_step"]

    assert dispatch.run_requires_loop(cfg, "lint_step", _context(work, issue)) is None
    assert get_forge().get_issue_comments(issue) == []


def test_auto_fixable_violation_is_fixed_then_passes(env):
    work, issue = _setup(env, lint=_lint_checks(fix=True))
    cfg = get_config().steps["lint_step"]
    head_before = _git(work, "rev-parse", "HEAD")
    assert not (work / "lint_ok").exists()

    rc = dispatch.run_requires_loop(cfg, "lint_step", _context(work, issue))

    assert rc is None
    assert (work / "lint_ok").read_text() == "ok"
    assert _git(work, "rev-parse", "HEAD") != head_before
    assert get_forge().get_issue_comments(issue) == []


def test_violation_without_fix_command_is_not_auto_fixed(env):
    """Same failing lint, no ``fix_command``: nothing is fixed, the step stops."""
    work, issue = _setup(env, lint=_lint_checks(fix=False))
    cfg = get_config().steps["lint_step"]

    rc = dispatch.run_requires_loop(cfg, "lint_step", _context(work, issue))

    assert rc not in (None, 0)
    assert not (work / "lint_ok").exists()


def test_unfixable_issue_input_violation_raises_decision_andon(env):
    work, issue = _setup(env, body=_DESIGN_BODY)
    cfg = get_config().steps["design_step"]

    rc = dispatch.run_requires_loop(cfg, "design_step", _context(work, issue))

    assert isinstance(rc, int) and rc != 0
    records = [
        r
        for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(issue))
        if r is not None
    ]
    assert len(records) == 1
    andon = records[0]
    assert andon.kind == "decision"
    assert andon.issue == issue
    assert andon.step == "design_step"
    assert len(andon.options) >= 1
    assert "reject" in andon.options
    labels = [lb["name"] for lb in get_forge().issue_get(issue, fields=["labels"])["labels"]]
    assert any("andon" in name or "attention" in name for name in labels)


def test_preexisting_test_failure_is_printed_as_block(env, capsys):
    work, issue = _setup(
        env,
        test={
            "command": [_PY, "-c", _TESTS_SCRIPT],
            "report": "junit",
            "report_path": "report.xml",
        },
    )
    cfg = get_config().steps["tests_step"]
    ctx = _context(work, issue)
    ctx["target_repo"] = "example/target"

    rc = dispatch.run_requires_loop(cfg, "tests_step", ctx)

    assert rc is None
    reports = parse_blocks(capsys.readouterr().out)
    assert len(reports) == 1
    report = reports[0]
    assert report.target_repo == "example/target"
    assert report.base_branch == "main"
    assert [f.test_id for f in report.failures] == ["t::test_a"]
    assert report.failures[0].file == "test_a.py"
    assert report.failures[0].base_commit == _git(work, "rev-parse", "origin/main")
