"""CommandTestsGate junit failures when baseline is unavailable (Refs #9575, #9645)."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.flaky_tests import FlakyTestCase
from issuesmith.gates.command import (
    BaselineUnavailable,
    CommandTestsGate,
    _baseline_junit_failed,
)
from issuesmith.gates.worktree import WORKTREE_GATES
from tests.test_command_gates_derived_allow import (
    _junit_command,
    _write_checks,
)
from tests.test_command_gates_derived_allow import _load_config as _load_derived_config
from tests.test_derived_allow_paths import (
    _MOD_BASE,
    _MOD_CHANGED,
    _TEST_USES_MOD,
    _commit_all,
    _make_repo,
    _write,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _install_script(tmp_path: Path, name: str, body: str) -> Path:
    bindir = tmp_path / "tools"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return bindir


def _prefix_path(bindir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PATH",
        f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
    )


def _load_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _junit_writer(*, cases: list[tuple[str, str, str]]) -> list[str]:
    lines = []
    for classname, name, file in cases:
        lines.append(
            f'<testcase classname="{classname}" name="{name}" file="{file}">'
            "<failure/></testcase>"
        )
    body = textwrap.dedent(
        f"""\
        import pathlib
        pathlib.Path("reports").mkdir(exist_ok=True)
        pathlib.Path("reports/junit.xml").write_text(
            '<?xml version="1.0"?>\\n'
            '<testsuites><testsuite>\\n'
            '{"\\n".join(lines)}\\n'
            '</testsuite></testsuites>\\n',
            encoding="utf-8",
        )
        raise SystemExit(1)
        """
    )
    return ["python3", "-c", body]


def _gate(
    root: Path,
    command: list[str],
    *,
    allow_paths: list[str] | None = None,
) -> CommandTestsGate:
    return CommandTestsGate(
        root,
        "main",
        command,
        report="junit",
        report_path="reports/junit.xml",
        allow_paths=allow_paths or [],
    )


def test_baseline_runs_head_failures_present_on_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9575 AC-1 — baseline command receives only cases whose files exist on base."""
    repo = _make_repo(
        tmp_path,
        {
            "tests/on_base.py": "def test_a():\n    assert False\n",
        },
    )
    _write(repo, {"tests/head_only.py": "def test_b():\n    assert False\n"})
    _commit_all(repo, "add head-only test")

    tools = _install_script(
        tmp_path,
        "baseline.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="C" name="on_base" file="tests/on_base.py"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)

    head_cases = [
        FlakyTestCase(test_id="C::on_base", file="tests/on_base.py"),
        FlakyTestCase(test_id="C::head_only", file="tests/head_only.py"),
    ]
    captured_env: list[str] = []
    from issuesmith.gates.command import run_command as real_run_command

    def spy_run_command(root, argv, **kwargs):
        extra = kwargs.get("extra_env") or {}
        raw = extra.get("ISSUESMITH_FAILED_JUNIT_CASES")
        if raw is not None:
            captured_env.append(raw)
        return real_run_command(root, argv, **kwargs)

    with patch(
        "issuesmith.gates.command.run_command",
        side_effect=spy_run_command,
    ):
        _baseline_junit_failed(
            repo,
            "main",
            [str(tools / "baseline.sh")],
            "reports/junit.xml",
            head_cases=head_cases,
        )

    assert len(captured_env) == 1
    captured = json.loads(captured_env[0])
    assert captured == [{"file": "tests/on_base.py", "id": "C::on_base"}]


def test_baseline_unavailable_when_requested_case_not_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9575 AC-2 — ignored env with empty junit returns None."""
    repo = _make_repo(tmp_path, {"tests/a.py": "def test_a():\n    pass\n"})
    tools = _install_script(
        tmp_path,
        "ignore_env.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite></testsuite></testsuites>
        EOF
        exit 0
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)

    result = _baseline_junit_failed(
        repo,
        "main",
        [str(tools / "ignore_env.sh")],
        "reports/junit.xml",
        head_cases=[FlakyTestCase(test_id="C::a", file="tests/a.py")],
    )
    assert isinstance(result, BaselineUnavailable)
    assert result.reason == "requested tests not in report: C::a"


@pytest.fixture()
def mod_repo(tmp_path: Path) -> Path:
    clone = _make_repo(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/mod.py": _MOD_BASE,
        "tests/test_uses_mod.py": _TEST_USES_MOD,
    })
    _write(clone, {"src/pkg/mod.py": _MOD_CHANGED})
    _commit_all(clone, "change mod")
    return clone


def test_out_of_scope_unverified_failure_is_junit_failure(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9645 AC1 — unverified out-of-scope failure is junit_failure with derived path."""
    _load_derived_config(tmp_path, monkeypatch)
    _write_checks(
        mod_repo,
        _junit_command(
            classname="ignored",
            name="test_total",
            file="tests/test_uses_mod.py",
        ),
    )
    gate = WORKTREE_GATES["tests"](mod_repo, ["src/pkg/mod.py"], "main")
    assert isinstance(gate, CommandTestsGate)
    with (
        patch(
            "issuesmith.gates.command._baseline_junit_failed",
            return_value=BaselineUnavailable("test"),
        ),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["ignored::test_total"]),
    ):
        violations = gate.check("", [])

    assert [v.rule_id for v in violations] == ["tests.junit_failure"]
    assert "base could not be checked" in violations[0].message
    assert "file=tests/test_uses_mod.py" in violations[0].message
    assert gate.derived_allow_paths == ["tests/test_uses_mod.py"]


def test_out_of_scope_failure_passing_on_base_is_junit_failure(tmp_path: Path) -> None:
    """Refs #9575 AC-4 — out-of-scope failure when base passes stays junit_failure."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=set()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["C::t"]),
    ):
        violations = gate.check("", [])

    assert [v.rule_id for v in violations] == ["tests.junit_failure"]


def test_out_of_scope_failure_failing_on_base_is_not_counted(tmp_path: Path) -> None:
    """Refs #9575 AC-5 — out-of-scope failure preexisting on base produces no violation."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value={"C::t"}),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
    ):
        violations = gate.check("", [])

    assert violations == []


def test_in_scope_and_unverified_out_of_scope_are_both_junit_failure(
    tmp_path: Path,
) -> None:
    """Refs #9645 AC2 — in-scope and unverified out-of-scope failures are junit_failure."""
    root = tmp_path
    gate = _gate(
        root,
        _junit_writer(
            cases=[
                ("C", "in", "tests/in_scope.py"),
                ("C", "out", "tests/out_scope.py"),
            ],
        ),
        allow_paths=["tests/in_scope.py"],
    )
    with (
        patch(
            "issuesmith.gates.command._baseline_junit_failed",
            return_value=BaselineUnavailable("test"),
        ),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["C::out"]),
        patch.object(
            gate,
            "_derive",
            return_value=["tests/in_scope.py", "tests/out_scope.py"],
        ) as derive,
    ):
        violations = gate.check("", [])

    assert [v.rule_id for v in violations] == ["tests.junit_failure", "tests.junit_failure"]
    messages = {v.location: v.message for v in violations}
    assert "baseline unavailable" in messages["C::in"]
    assert "base could not be checked" in messages["C::out"]
    assert sorted(derive.call_args[0][0]) == ["C::in", "C::out"]


def test_preexisting_only_failure_is_recorded_on_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9981 AC-1 — sole base failure yields no violation but populates preexisting_failures."""

    origin = _make_repo(tmp_path / "origin", {"tests/a.py": "def test_t1():\n    pass\n"})
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], capture_output=True, check=True)
    _write(clone, {"tests/a.py": "def test_t1():\n    assert False\n"})
    _commit_all(clone, "fail on head")
    tools = _install_script(
        tmp_path,
        "junit.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="S" name="T1" file="tests/a.py"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    cmd = [str(tools / "junit.sh")]
    _git(origin, "checkout", "main")
    _git(clone, "fetch", "origin")
    _git(clone, "merge", "origin/main")

    gate = _gate(clone, cmd)
    assert isinstance(gate, CommandTestsGate)
    violations = gate.check("", [])
    assert violations == []
    assert len(gate.preexisting_failures) == 1
    recorded = gate.preexisting_failures[0]
    assert recorded.test_id == "S::T1"
    assert recorded.file == "tests/a.py"
    assert recorded.command == tuple(cmd)
    proc = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "--verify", "origin/main^{commit}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert recorded.base_commit == proc.stdout.strip()


def test_head_report_missing_names_report_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10262 AC1 — missing head junit report explains path in command_failure."""
    repo = _make_repo(tmp_path, {"tests/a.py": "def test_a():\n    pass\n"})
    tools = _install_script(
        tmp_path,
        "wrong_place.sh",
        """\
        #!/bin/sh
        mkdir -p elsewhere
        cat > elsewhere/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="C" name="a" file="tests/a.py"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    gate = _gate(repo, [str(tools / "wrong_place.sh")])
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.command_failure"
    lines = violations[0].message.rstrip().split("\n")
    assert lines[-1] == "junit report not found: reports/junit.xml (rc=1)"


def test_head_report_without_failed_testcase_names_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10262 AC2 — junit with no failures explains empty report in command_failure."""
    repo = _make_repo(tmp_path, {"tests/a.py": "def test_a():\n    pass\n"})
    tools = _install_script(
        tmp_path,
        "empty_failures.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="C" name="a" file="tests/a.py"/>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    gate = _gate(repo, [str(tools / "empty_failures.sh")])
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.command_failure"
    lines = violations[0].message.rstrip().split("\n")
    assert lines[-1] == (
        "junit report has no failed testcase: reports/junit.xml (rc=1)"
    )


def test_baseline_report_missing_reason_in_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10262 AC4 — baseline missing report yields reason on in-scope junit_failure."""
    origin = _make_repo(
        tmp_path / "origin",
        {"tests/in_scope.py": "def test_t():\n    pass\n"},
    )
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(origin), str(clone)],
        capture_output=True,
        check=True,
    )
    _write(clone, {".head_marker": "1", "tests/in_scope.py": "def test_t():\n    assert False\n"})
    _commit_all(clone, "head-only marker and failure")
    tools = _install_script(
        tmp_path,
        "head_only_junit.sh",
        """\
        #!/bin/sh
        if [ -f .head_marker ]; then
          mkdir -p reports
          cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="C" name="t" file="tests/in_scope.py"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        fi
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    _git(clone, "fetch", "origin")
    _git(clone, "merge", "origin/main")
    gate = CommandTestsGate(
        clone,
        "main",
        [str(tools / "head_only_junit.sh")],
        report="junit",
        report_path="reports/junit.xml",
        allow_paths=["tests/in_scope.py"],
    )
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.junit_failure"
    assert violations[0].message == (
        "C::t baseline unavailable: report not found: reports/junit.xml (rc=1)"
    )
    assert gate.preexisting_failures == []
