"""No-change finish: ``repairs_tests`` metadata, JUnit outcomes, the check, the record, implement.

The check tests run a real command declared in ``.issuesmith/checks.yaml`` in a temporary
git repository with an ``origin`` remote; ``check_repaired_tests``, ``run_command`` and
``read_junit_outcomes`` are not replaced. The merge of an empty branch is covered by
``test_develop_merge_step.py::test_not_ahead_of_base_finishes_without_merging``.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.forge import LocalForge

from issuesmith import engine
from issuesmith.config import get_config, reset_config_cache
from issuesmith.context_hook import parse_repairs_tests, validate_issue_metadata
from issuesmith.errors import InvalidValueError
from issuesmith.flaky_tests import FlakyTestCase
from issuesmith.gates.command import read_junit_outcomes
from issuesmith.lines.develop import implement, no_change
from issuesmith.contract import StepContext

_KEY = "implementation:implement.md"


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    templates = tmp_path / "prompts"
    templates.mkdir()
    data["paths"] = {**data["paths"], "template_dir": str(templates)}
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    reset_config_cache()
    return tmp_path


def _template(env: Path, text: str) -> None:
    (env / "prompts" / "implement.md").write_text(text)


def _step():
    return get_config().steps["implement"]


def _ctx(wt: Path, issue: int) -> StepContext:
    return StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(wt),
        source="t",
        workflow_name="w",
        worktree_path=str(wt),
        branch="issue-1",
        allow_paths="- own.txt",
    )


pytestmark = pytest.mark.usefixtures("tmp_config")

REPORT = "report.xml"
A = FlakyTestCase("pkg.test_a::test_one", "tests/test_a.py")
B = FlakyTestCase("pkg.test_a::test_two", "tests/test_a.py")

# Writes a JUnit report from the file ``outcomes.txt`` ("id outcome" per line).
_SCRIPT = """\
import sys
from xml.sax.saxutils import quoteattr
rows = []
for line in open("outcomes.txt").read().splitlines():
    tid, outcome = line.split()
    cls, name = tid.split("::")
    inner = {"passed": "", "failed": "<failure message='x'/>", "error": "<error message='x'/>",
             "skipped": "<skipped/>"}[outcome]
    rows.append("<testcase classname=%s name=%s>%s</testcase>" % (quoteattr(cls), quoteattr(name), inner))
open("report.xml", "w").write("<testsuite>" + "".join(rows) + "</testsuite>")
sys.exit(1 if any(" failed" in l or " error" in l for l in open("outcomes.txt")) else 0)
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _checks(report_path: str | None = REPORT) -> dict:
    test: dict = {"command": [sys.executable, "run_tests.py"]}
    if report_path:
        test.update(report="junit", report_path=report_path)
    return {"lint": {"command": ["true"]}, "test": test}


def _make(root: Path, outcomes: str, checks: dict | None = None) -> Path:
    origin = root / "no-change-origin.git"
    work = root / "nc-work"
    work.mkdir()
    _git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    _git(work, "config", "commit.gpgsign", "false")
    (work / ".issuesmith").mkdir()
    (work / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(checks or _checks()))
    (work / "run_tests.py").write_text(_SCRIPT)
    (work / "outcomes.txt").write_text(outcomes)
    (work / ".gitignore").write_text("report.xml\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "issue-1")
    return work


PASS_ALL = f"{A.test_id} passed\n{B.test_id} passed\n"


# --- metadata --------------------------------------------------------------------------

_GOOD = [{"id": "a::b", "file": "tests/x.py"}]


def test_parse_repairs_tests_absent_and_valid():
    assert parse_repairs_tests({}) == ()
    assert parse_repairs_tests({"repairs_tests": None}) == ()
    assert parse_repairs_tests({"repairs_tests": _GOOD}) == (FlakyTestCase("a::b", "tests/x.py"),)


@pytest.mark.parametrize(
    "value",
    [
        "a::b",
        [],
        [{"file": "x.py"}],
        [{"id": "a"}],
        [{"id": "a", "file": "x.py", "more": 1}],
        [{"id": "", "file": "x.py"}],
        [{"id": "a", "file": ""}],
        [{"id": "a", "file": "../x.py"}],
        [{"id": "a", "file": "x.py"}, {"id": "a", "file": "y.py"}],
        ["a"],
    ],
)
def test_parse_repairs_tests_rejects_bad_shapes(value):
    with pytest.raises(InvalidValueError) as err:
        parse_repairs_tests({"repairs_tests": value})
    assert str(err.value).startswith("repairs_tests")
    violations = [
        v
        for v in validate_issue_metadata(
            {"target_repo": "x/y", "repairs_tests": value}, enforce_empty_allow_paths=False
        )
        if v.field == "repairs_tests"
    ]
    assert len(violations) == 1 and violations[0].code == "invalid_repairs_tests"


# --- JUnit outcomes --------------------------------------------------------------------


def test_read_junit_outcomes(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text(
        "<testsuite>"
        "<testcase classname='c' name='p'/>"
        "<testcase classname='c' name='f'><failure/></testcase>"
        "<testcase classname='c' name='e'><error/></testcase>"
        "<testcase classname='c' name='s'><skipped/></testcase>"
        "<testcase classname='c' name='dup'/>"
        "<testcase classname='c' name='dup'><failure/></testcase>"
        "</testsuite>"
    )
    assert read_junit_outcomes(path) == {
        "c::p": "passed",
        "c::f": "failed",
        "c::e": "error",
        "c::s": "skipped",
        "c::dup": "failed",
    }
    path.write_text("<testsuite")
    assert read_junit_outcomes(path) is None
    assert read_junit_outcomes(tmp_path / "missing.xml") is None


# --- check -----------------------------------------------------------------------------


def test_check_accepts_when_all_pass(tmp_path):
    work = _make(tmp_path, PASS_ALL)
    check = no_change.check_repaired_tests(work, "main", [A, B])
    assert check.accepted and check.reason == ""
    assert check.base_commit == _git(work, "rev-parse", "HEAD")
    assert check.tests == (A, B)
    assert _git(work, "status", "--porcelain") == ""


def test_check_names_each_offending_test(tmp_path):
    c = FlakyTestCase("pkg.test_a::test_three", "tests/test_a.py")
    d = FlakyTestCase("pkg.test_a::test_four", "tests/test_a.py")
    work = _make(tmp_path, f"{A.test_id} failed\n{B.test_id} skipped\n{d.test_id} error\n")
    check = no_change.check_repaired_tests(work, "main", [A, B, c, d])
    assert not check.accepted
    assert f"still failing: {A.test_id}, {d.test_id}" in check.reason
    assert f"missing from report: {c.test_id}" in check.reason
    assert f"skipped: {B.test_id}" in check.reason


def test_check_refuses_without_junit_report_configuration(tmp_path):
    work = _make(tmp_path, PASS_ALL, _checks(report_path=None))
    check = no_change.check_repaired_tests(work, "main", [A])
    assert check.reason == "no JUnit report configured in .issuesmith/checks.yaml"


def test_check_refuses_unreadable_report(tmp_path):
    work = _make(tmp_path, PASS_ALL, _checks("other.xml"))
    check = no_change.check_repaired_tests(work, "main", [A])
    assert check.reason == "JUnit report not readable: other.xml"


def test_check_refuses_command_that_cannot_start(tmp_path):
    checks = _checks()
    checks["test"]["command"] = ["/nonexistent/binary"]
    work = _make(tmp_path, PASS_ALL, checks)
    check = no_change.check_repaired_tests(work, "main", [A])
    assert check.reason.startswith("test command could not start: ")


def test_check_refuses_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("ISSUESMITH_COMMAND_TIMEOUT_SEC", "1")
    from issuesmith.gates import command as gate_command

    monkeypatch.setattr(gate_command, "_command_timeout_sec", lambda: 0.5)
    checks = _checks()
    checks["test"]["command"] = [sys.executable, "-c", "import time; time.sleep(5)"]
    work = _make(tmp_path, PASS_ALL, checks)
    assert no_change.check_repaired_tests(work, "main", [A]).reason == "test command timed out"


def test_check_refuses_dirty_worktree(tmp_path):
    work = _make(tmp_path, PASS_ALL)
    (work / "new.txt").write_text("x")
    assert no_change.check_repaired_tests(work, "main", [A]).reason == "worktree has uncommitted changes"


def test_check_refuses_when_head_is_not_base(tmp_path):
    work = _make(tmp_path, PASS_ALL)
    (work / "new.txt").write_text("x")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "more")
    assert no_change.check_repaired_tests(work, "main", [A]).reason.startswith("base moved: HEAD ")


def test_check_refuses_failed_fetch(tmp_path):
    work = _make(tmp_path, PASS_ALL)
    assert no_change.check_repaired_tests(work, "nope", [A]).reason.startswith(
        "fetch of origin/nope failed"
    )


def test_refused_and_ok_constructors_validate():
    with pytest.raises(ValueError):
        no_change.NoChangeCheck(True, "x", (), "reason")
    with pytest.raises(ValueError):
        no_change.NoChangeCheck(False, "x", (), "")


# --- record ----------------------------------------------------------------------------


def _record_path(issue: int) -> Path:
    return get_config().paths.exec_jsonl.parent / "no-change" / f"{issue}.json"


def test_record_round_trip_and_refusals(env, caplog):
    work = _make(env, PASS_ALL)
    check = no_change.check_repaired_tests(work, "main", [A, B])
    no_change.write_record(7, check)
    got = no_change.accepted_for_head(7, work, "main")
    assert got.accepted and got.tests == (A, B) and got.base_commit == check.base_commit

    path = _record_path(7)
    path.write_text(path.read_text().replace('"version": 1', '"version": 2'))
    assert "version" in no_change.accepted_for_head(7, work, "main").reason

    with caplog.at_level(logging.WARNING):
        path.write_text("{not json")
        assert not no_change.accepted_for_head(7, work, "main").accepted
        path.write_text('{"version": 1}')
        assert not no_change.accepted_for_head(7, work, "main").accepted
    assert str(path) in caplog.text

    no_change.write_record(7, check)
    path.write_text(path.read_text().replace(check.base_commit, "0" * 40))
    assert not no_change.accepted_for_head(7, work, "main").accepted

    no_change.clear_record(7)
    assert "missing" in no_change.accepted_for_head(7, work, "main").reason


# --- implement -------------------------------------------------------------------------


def _issue_with(env, tests: list | None) -> int:
    meta = {"target_repo": "x/y"}
    if tests is not None:
        meta["repairs_tests"] = tests
    body = "```yaml\n" + yaml.safe_dump(meta) + "```\n"
    return LocalForge(env / "forge").issue_create("title", body)


def _implement(env, work, issue):
    _template(env, "Issue $issue_number\n")
    with engine.scripted_replies({_KEY: "nothing to do\n"}):
        return implement.run(_ctx(work, issue), _step())


_LISTED = [{"id": A.test_id, "file": A.file}, {"id": B.test_id, "file": B.file}]


def test_implement_finishes_without_change_and_comments(env):
    work = _make(env, PASS_ALL)
    issue = _issue_with(env, _LISTED)
    stale = _record_path(issue)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("stale")

    result = _implement(env, work, issue)

    assert result.status == "done" and result.markers == ["IMPL_DONE"]
    head = _git(work, "rev-parse", "HEAD")
    comments = LocalForge(env / "forge").get_issue_comments(issue)
    assert len(comments) == 1
    assert head in comments[0]["body"]
    assert A.test_id in comments[0]["body"] and B.test_id in comments[0]["body"]
    assert no_change.accepted_for_head(issue, work, "main").accepted


def test_implement_removes_old_record_before_engine(env):
    work = _make(env, f"{A.test_id} failed\n{B.test_id} passed\n")
    issue = _issue_with(env, _LISTED)
    stale = _record_path(issue)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("stale")

    result = _implement(env, work, issue)

    assert result.andon.rule_id == "implement.no_commit"
    assert f"still failing: {A.test_id}" in result.andon.summary
    assert not stale.exists()
    assert LocalForge(env / "forge").get_issue_comments(issue) == []


def test_implement_refuses_dirty_worktree_without_record(env):
    work = _make(env, PASS_ALL)
    (work / "untracked.txt").write_text("x")
    issue = _issue_with(env, _LISTED)

    result = _implement(env, work, issue)

    assert result.andon.rule_id == "implement.no_commit"
    assert "worktree has uncommitted changes" in result.andon.summary
    assert result.andon.facts == {"no_change_reason": "worktree has uncommitted changes"}
    assert not _record_path(issue).exists()


def test_implement_without_repairs_tests_is_unchanged(env):
    work = _make(env, PASS_ALL)
    result = _implement(env, work, _issue_with(env, None))
    assert result.andon.summary == "implementation produced no commit"


def test_implement_with_malformed_repairs_tests_names_the_error(env):
    work = _make(env, PASS_ALL)
    result = _implement(env, work, _issue_with(env, []))
    assert result.andon.summary.startswith("implementation produced no commit: repairs_tests")
