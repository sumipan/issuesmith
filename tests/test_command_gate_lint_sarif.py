"""CommandLintGate against real git repositories and small scripted commands.

Each test builds a bare origin, a clone and a feature branch under ``tmp_path``.
The lint command is a committed Python script that reads ``lint_data.json``
(which differs between base and branch) and writes a fixed SARIF document.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from issuesmith.gates.base import ContractInput
from issuesmith.gates.command import CommandLintGate
from issuesmith.repair import AutoFixIncomplete
from issuesmith.target_checks import TargetSetupError, load_target_checks

FINDING_A = ["E1", "src/a.py", 3, "unused import"]
FINDING_A_MOVED = ["E1", "src/a.py", 9, "unused import"]
FINDING_B = ["E2", "src/b.py", 7, "bad thing"]
REPORT = "reports/lint.sarif"

LINT_SCRIPT = """\
import json
import sys
from pathlib import Path

data = json.loads(Path("lint_data.json").read_text())
findings = data["findings"]
mode = data.get("report", "sarif")
results = [
    {
        "ruleId": rule,
        "message": {"text": text},
        "locations": [{"physicalLocation": {
            "artifactLocation": {"uri": uri},
            "region": {"startLine": line},
        }}],
    }
    for rule, uri, line, text in findings
]
Path("reports").mkdir(exist_ok=True)
if mode == "sarif":
    Path("reports/lint.sarif").write_text(json.dumps({"runs": [{"results": results}]}))
elif mode == "garbage":
    Path("reports/lint.sarif").write_text("this is not json")
print("lint-output-marker")
rc = data.get("rc")
sys.exit((1 if findings else 0) if rc is None else rc)
"""

FIX_SCRIPT = """\
import json
from pathlib import Path

path = Path("lint_data.json")
data = json.loads(path.read_text())
data["findings"] = []
path.write_text(json.dumps(data))
"""

NOOP_SCRIPT = "print('fix did nothing')\n"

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


def _data(findings: list, **extra: object) -> str:
    return json.dumps({"findings": findings, **extra})


def _checks(*, sarif: bool = True, fix: bool = False, setup: str | None = None) -> str:
    lint: dict = {"command": [sys.executable, "lint.py"]}
    if fix:
        lint["fix_command"] = [sys.executable, "fix.py"]
    if sarif:
        lint.update(report="sarif", report_path=REPORT)
    doc: dict = {"lint": lint}
    if setup:
        doc["setup"] = {
            "command": [sys.executable, "setup.py", setup],
            "inputs": [".issuesmith/checks.yaml"],
        }
    return json.dumps(doc)


def _make_repo(
    tmp_path: Path,
    base_data: str,
    branch_data: str,
    *,
    base_checks: str | None = None,
    branch_checks: str | None = None,
    fix: str = "none",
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
    files = {
        "lint.py": LINT_SCRIPT,
        "fix.py": FIX_SCRIPT if fix == "repair" else NOOP_SCRIPT,
        "setup.py": SETUP_SCRIPT,
        ".gitignore": "reports/\n",
        "lint_data.json": base_data,
        ".issuesmith/checks.yaml": base_checks or _checks(),
    }
    _write(work, files)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "base")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feature")
    _write(work, {
        "lint_data.json": branch_data,
        ".issuesmith/checks.yaml": branch_checks or base_checks or _checks(),
    })
    _git(work, "add", "-A")
    _git(work, "commit", "--allow-empty", "-m", "branch")
    return work


def _gate(work: Path) -> CommandLintGate:
    checks = load_target_checks(work)
    assert checks is not None
    lint = checks.lint
    return CommandLintGate(
        work,
        lint.command,
        lint.fix_command,
        base_branch="main",
        report=lint.report,
        report_path=lint.report_path,
    )


def test_only_findings_added_on_branch_are_reported(tmp_path: Path) -> None:
    work = _make_repo(tmp_path, _data([FINDING_A]), _data([FINDING_A, FINDING_B]))

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert violations[0].message == "src/b.py:7: E2 bad thing"
    assert not (work / REPORT).exists()


def test_extra_duplicate_of_a_baseline_finding_counts_as_new(tmp_path: Path) -> None:
    work = _make_repo(tmp_path, _data([FINDING_A]), _data([FINDING_A, FINDING_A]))

    violations = _gate(work).check("", [])

    assert [v.message for v in violations] == ["src/a.py:3: E1 unused import"]


def test_findings_all_present_on_base_give_no_violation(tmp_path: Path) -> None:
    work = _make_repo(tmp_path, _data([FINDING_A]), _data([FINDING_A_MOVED]))

    assert _gate(work).check("", []) == []


@pytest.mark.parametrize("mode", ["garbage", "none"])
def test_unusable_report_reports_the_command_output(tmp_path: Path, mode: str) -> None:
    work = _make_repo(
        tmp_path, _data([FINDING_A]), _data([FINDING_A, FINDING_B], report=mode)
    )

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert "lint-output-marker" in violations[0].message
    assert "src/b.py" not in violations[0].message


def test_exit_code_mode_passes_on_zero(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([], rc=0), _data([], rc=0),
        base_checks=_checks(sarif=False),
    )

    assert _gate(work).check("", []) == []


@pytest.mark.parametrize("with_fix", [False, True])
def test_exit_code_mode_failure_is_auto_fixable_only_with_fix_command(
    tmp_path: Path, with_fix: bool
) -> None:
    work = _make_repo(
        tmp_path, _data([], rc=0), _data([], rc=3),
        base_checks=_checks(sarif=False, fix=with_fix),
    )

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert "lint-output-marker" in violations[0].message
    assert violations[0].auto_fixable is with_fix


def test_fix_command_that_repairs_findings_succeeds(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([]), _data([FINDING_B]),
        base_checks=_checks(fix=True), fix="repair",
    )
    gate = _gate(work)
    assert gate.check("", [])
    inp = ContractInput(body="", labels=[])

    assert gate.fix(inp) is inp
    assert gate.check("", []) == []


def test_fix_command_that_leaves_findings_raises_incomplete(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([]), _data([FINDING_B]), base_checks=_checks(fix=True),
    )

    with pytest.raises(AutoFixIncomplete) as err:
        _gate(work).fix(ContractInput(body="", labels=[]))

    remaining = err.value.remaining
    assert [v.message for v in remaining] == ["src/b.py:7: E2 bad thing"]
    assert remaining[0].auto_fixable is False


def test_setup_broken_by_branch_is_reported_as_setup_failure(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([]), _data([]),
        base_checks=_checks(setup="ok"), branch_checks=_checks(setup="fail"),
    )

    violations = _gate(work).check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "setup.command_failure"
    assert "setup-output-marker" in violations[0].message


def test_setup_failure_without_changed_inputs_propagates(tmp_path: Path) -> None:
    work = _make_repo(
        tmp_path, _data([]), _data([FINDING_B]), base_checks=_checks(setup="fail"),
    )

    with pytest.raises(TargetSetupError):
        _gate(work).check("", [])
