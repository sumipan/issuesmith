"""CommandTestsGate baseline broken detection (Refs #9575)."""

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
from issuesmith.gates import is_non_repairable_rule_id
from issuesmith.gates.command import CommandTestsGate, _baseline_junit_failed
from tests.test_derived_allow_paths import _commit_all, _make_repo, _write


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
    assert result is None


def test_out_of_scope_unverified_failure_is_base_broken(tmp_path: Path) -> None:
    """Refs #9575 AC-3 — out-of-scope rerun failure with baseline None is base_broken."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=None),
        patch("issuesmith.gates.worktree.changed_files", return_value=["src/in_scope.py"]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["C::t"]),
    ):
        violations = gate.check("", [])

    assert [v.rule_id for v in violations] == ["tests.base_broken"]
    assert "tests/out_scope.py" in violations[0].message
    assert gate.derived_allow_paths == []
    assert not [v for v in violations if v.rule_id == "tests.junit_failure"]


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


def test_in_scope_and_base_broken_both_reported(tmp_path: Path) -> None:
    """Refs #9575 AC-6 — in-scope junit_failure and out-of-scope base_broken together."""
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
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=None),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["C::out"]),
        patch.object(gate, "_derive", return_value=["tests/in_scope.py"]) as derive,
    ):
        violations = gate.check("", [])

    rule_ids = sorted(v.rule_id for v in violations)
    assert rule_ids == ["tests.base_broken", "tests.junit_failure"]
    assert derive.call_args[0][0] == ["C::in"]
    assert gate.derived_allow_paths == ["tests/in_scope.py"]


def test_base_broken_is_non_repairable() -> None:
    """Refs #9575 AC-7 — tests.base_broken is non-repairable."""
    assert is_non_repairable_rule_id("tests.base_broken") is True
