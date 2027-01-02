"""CommandTestsGate against real git repositories and small scripted commands.

Each test builds a bare origin, a clone and a feature branch under ``tmp_path``.
The test command is a committed Python script that reads ``tests_data.json``
(which differs between base and branch) and writes a fixed JUnit document. When
``ISSUESMITH_FAILED_JUNIT_CASES`` is set it applies the optional ``rerun``
overrides from that file, which models a diagnostic rerun.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from issuesmith.gates.command import CommandTestsGate
from issuesmith.target_checks import TargetSetupError, load_target_checks

REPORT = "reports/junit.xml"
CHANGED_FILE = "tests/test_changed.py"
OTHER_FILE = "tests/test_other.py"

TEST_SCRIPT = """\
import json
import os
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

data = json.loads(Path("tests_data.json").read_text())
if os.environ.get("ISSUESMITH_FAILED_JUNIT_CASES") and "rerun" in data:
    data = {**data, **data["rerun"]}
cases = data.get("cases", [])
mode = data.get("report", "ok")
Path("reports").mkdir(exist_ok=True)
if mode == "ok":
    parts = []
    for case in cases:
        body = '<failure message="boom"/>' if case.get("fail") else ""
        parts.append(
            "<testcase classname=%s name=%s file=%s>%s</testcase>"
            % (quoteattr(case["classname"]), quoteattr(case["name"]),
               quoteattr(case["file"]), body)
        )
    Path("reports/junit.xml").write_text(
        "<testsuites><testsuite>" + "".join(parts) + "</testsuite></testsuites>"
    )
elif mode == "malformed":
    Path("reports/junit.xml").write_text("<testsuite><testcase")
print("tests-output-marker")
rc = data.get("rc")
sys.exit((1 if any(c.get("fail") for c in cases) else 0) if rc is None else rc)
"""

SETUP_SCRIPT = """\
import sys

print("setup-output-marker")
sys.exit(1 if sys.argv[1] == "fail" else 0)
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _case(file: str, name: str, *, fail: bool, classname: str | None = None) -> dict:
    return {
        "classname": classname or file.removesuffix(".py").replace("/", "."),
        "name": name,
        "file": file,
        "fail": fail,
    }


def _data(cases: list[dict], **extra: object) -> str:
    return json.dumps({"cases": cases, **extra})


def _checks(*, junit: bool = True, setup: str | None = None, inputs: str = "") -> str:
    test: dict = {"command": [sys.executable, "run_tests.py"]}
    if junit:
        test.update(report="junit", report_path=REPORT)
    doc: dict = {"test": test}
    if setup:
        doc["setup"] = {
            "command": [sys.executable, "setup.py", setup],
            "inputs": [inputs or ".issuesmith/checks.yaml"],
        }
    return json.dumps(doc)


def _make_repo(
    tmp_path: Path,
    base_data: str,
    branch_data: str,
    *,
    base_checks: str | None = None,
    branch_checks: str | None = None,
    branch_files: dict[str, str] | None = None,
) -> Path:
    """Bare origin + clone; ``main`` pushed, then a feature branch with changes."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(origin)],
        check=True, capture_output=True,
    )
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-B", "main")
    _write(work, {
        "run_tests.py": TEST_SCRIPT,
        "setup.py": SETUP_SCRIPT,
        ".gitignore": "reports/\n",
        "tests_data.json": base_data,
        "deps.txt": "deps\n",
        OTHER_FILE: "# unchanged on the branch\n",
        ".issuesmith/checks.yaml": base_checks or _checks(),
    })
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "base")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feature")
    _write(work, {
        "tests_data.json": branch_data,
        ".issuesmith/checks.yaml": branch_checks or base_checks or _checks(),
        **(branch_files or {}),
    })
    _git(work, "add", "-A")
    _git(work, "commit", "--allow-empty", "-m", "branch")
    return work


def _gate(work: Path, allow_paths: tuple[str, ...] = ()) -> CommandTestsGate:
    checks = load_target_checks(work)
    assert checks is not None
    test = checks.test
    return CommandTestsGate(
        work, "main", test.command, test.report, test.report_path, allow_paths
    )


def _origin_main(work: Path) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "origin/main"],
        cwd=work, check=True, capture_output=True, text=True,
    )
    return proc.stdout.strip()


def test_failure_in_file_changed_on_branch_is_a_junit_failure(
    tmp_path: Path, tmp_config: Path
) -> None:
    failing = _case(CHANGED_FILE, "test_new", fail=True)
    passing = _case(CHANGED_FILE, "test_new", fail=False)
    work = _make_repo(
        tmp_path, _data([]), _data([failing], rerun={"cases": [passing], "rc": 0}),
        branch_files={CHANGED_FILE: "# added on the branch\n"},
    )
    gate = _gate(work)

    violations = gate.check("", [])

    assert [(v.rule_id, v.severity) for v in violations] == [("tests.junit_failure", "fail")]
    assert violations[0].location == "tests.test_changed::test_new"
    assert gate.preexisting_failures == []
    assert gate.flaky_tests == []
    assert not (work / REPORT).exists()


def test_failure_in_allow_paths_file_is_in_scope_without_rerun(
    tmp_path: Path, tmp_config: Path
) -> None:
    failing = _case(OTHER_FILE, "test_x", fail=True)
    passing = _case(OTHER_FILE, "test_x", fail=False)
    base = _data([passing])
    branch = _data([failing], rerun={"cases": [passing], "rc": 0})
    work = _make_repo(tmp_path, base, branch)

    violations = _gate(work, allow_paths=("tests/*.py",)).check("", [])

    assert [v.rule_id for v in violations] == ["tests.junit_failure"]
    assert violations[0].location == "tests.test_other::test_x"


def test_failure_also_failing_on_base_is_preexisting(tmp_path: Path) -> None:
    failing = _case(OTHER_FILE, "test_x[1]", fail=True)
    work = _make_repo(
        tmp_path,
        _data([failing]),
        _data([failing], note="branch touches the data file only"),
    )
    gate = _gate(work)

    assert gate.check("", []) == []

    assert len(gate.preexisting_failures) == 1
    recorded = gate.preexisting_failures[0]
    assert recorded.test_id == "tests.test_other::test_x[1]"
    assert recorded.file == OTHER_FILE
    assert recorded.base_commit == _origin_main(work)


def test_new_failure_of_another_parameter_is_not_preexisting(
    tmp_path: Path, tmp_config: Path
) -> None:
    base = _data([
        _case(OTHER_FILE, "test_x[1]", fail=False),
        _case(OTHER_FILE, "test_x[2]", fail=True),
    ])
    branch = _data([
        _case(OTHER_FILE, "test_x[1]", fail=True),
        _case(OTHER_FILE, "test_x[2]", fail=True),
    ])
    work = _make_repo(tmp_path, base, branch)
    gate = _gate(work)

    violations = gate.check("", [])

    assert [(v.rule_id, v.location) for v in violations] == [
        ("tests.junit_failure", "tests.test_other::test_x[1]")
    ]
    assert [f.test_id for f in gate.preexisting_failures] == ["tests.test_other::test_x[2]"]


def test_same_parameter_failing_on_base_and_branch_is_preexisting(tmp_path: Path) -> None:
    base = _data([
        _case(OTHER_FILE, "test_x[1]", fail=False),
        _case(OTHER_FILE, "test_x[2]", fail=True),
    ])
    branch = _data([
        _case(OTHER_FILE, "test_x[1]", fail=False),
        _case(OTHER_FILE, "test_x[2]", fail=True),
    ])
    work = _make_repo(tmp_path, base, branch)
    gate = _gate(work)

    assert gate.check("", []) == []

    assert [f.test_id for f in gate.preexisting_failures] == ["tests.test_other::test_x[2]"]


def test_rerun_compares_parameters_of_one_test_separately(
    tmp_path: Path, tmp_config: Path
) -> None:
    fail1 = _case(OTHER_FILE, "test_x[1]", fail=True)
    fail2 = _case(OTHER_FILE, "test_x[2]", fail=True)
    pass1 = _case(OTHER_FILE, "test_x[1]", fail=False)
    pass2 = _case(OTHER_FILE, "test_x[2]", fail=False)
    work = _make_repo(
        tmp_path,
        _data([pass1, pass2]),
        _data([fail1, fail2], rerun={"cases": [fail1, pass2], "rc": 1}),
    )
    gate = _gate(work)

    violations = gate.check("", [])

    assert sorted((v.rule_id, v.location) for v in violations) == [
        ("tests.flaky", "tests.test_other::test_x[2]"),
        ("tests.junit_failure", "tests.test_other::test_x[1]"),
    ]


def test_out_of_scope_failure_passing_on_rerun_is_flaky(tmp_path: Path) -> None:
    failing = _case(OTHER_FILE, "test_x", fail=True)
    passing = _case(OTHER_FILE, "test_x", fail=False)
    work = _make_repo(
        tmp_path,
        _data([passing]),
        _data([failing], rerun={"cases": [passing], "rc": 0}),
    )
    gate = _gate(work)

    violations = gate.check("", [])

    assert [(v.rule_id, v.severity) for v in violations] == [("tests.flaky", "warn")]
    assert violations[0].location == "tests.test_other::test_x"
    assert [(c.test_id, c.file) for c in gate.flaky_tests] == [
        ("tests.test_other::test_x", OTHER_FILE)
    ]


def test_out_of_scope_failure_still_failing_on_rerun_is_a_junit_failure(
    tmp_path: Path, tmp_config: Path
) -> None:
    failing = _case(OTHER_FILE, "test_x", fail=True)
    passing = _case(OTHER_FILE, "test_x", fail=False)
    work = _make_repo(tmp_path, _data([passing]), _data([failing]))
    gate = _gate(work)

    violations = gate.check("", [])

    assert [(v.rule_id, v.severity) for v in violations] == [("tests.junit_failure", "fail")]
    assert violations[0].location == "tests.test_other::test_x"
    assert gate.flaky_tests == []


def test_rerun_report_with_a_different_file_is_not_flaky(
    tmp_path: Path, tmp_config: Path
) -> None:
    failing = _case(OTHER_FILE, "test_x", fail=True)
    passing_elsewhere = _case("tests/test_moved.py", "test_x", fail=False,
                              classname="tests.test_other")
    work = _make_repo(
        tmp_path,
        _data([_case(OTHER_FILE, "test_x", fail=False)]),
        _data([failing], rerun={"cases": [passing_elsewhere], "rc": 0}),
    )
    gate = _gate(work)

    violations = gate.check("", [])

    assert [v.rule_id for v in violations] == ["tests.junit_failure"]
    assert gate.flaky_tests == []


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("none", "junit report not found: " + REPORT),
        ("malformed", "junit report unreadable: " + REPORT),
        ("ok", "junit report has no failed testcase: " + REPORT),
    ],
)
def test_unusable_junit_report_reports_output_and_reason(
    tmp_path: Path, mode: str, reason: str
) -> None:
    data = _data([_case(OTHER_FILE, "test_x", fail=False)], report=mode, rc=2)
    work = _make_repo(tmp_path, data, data)

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "tests.command_failure"
    assert "tests-output-marker" in violations[0].message
    assert reason in violations[0].message
    assert violations[0].message.index("tests-output-marker") < violations[0].message.index(reason)


def test_setup_broken_by_branch_is_reported_as_setup_failure(tmp_path: Path) -> None:
    data = _data([])
    work = _make_repo(
        tmp_path, data, data,
        base_checks=_checks(setup="ok"), branch_checks=_checks(setup="fail"),
    )

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "setup.command_failure"
    assert "setup-output-marker" in violations[0].message


def test_setup_failure_without_changed_inputs_propagates(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([]), _data([], note="changed"),
        base_checks=_checks(setup="fail", inputs="deps.txt"),
    )

    with pytest.raises(TargetSetupError):
        _gate(work).check("", [])


def test_exit_code_mode_passes_on_zero(tmp_path: Path) -> None:
    data = _data([], rc=0)
    work = _make_repo(tmp_path, data, data, base_checks=_checks(junit=False))

    assert _gate(work).check("", []) == []


def test_exit_code_mode_failure_is_a_command_failure(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([], rc=0), _data([], rc=4), base_checks=_checks(junit=False)
    )

    violations = _gate(work).check("", [])

    assert [v.rule_id for v in violations] == ["tests.command_failure"]
    assert "tests-output-marker" in violations[0].message
