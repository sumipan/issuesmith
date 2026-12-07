"""CommandTestsGate out-of-scope flaky detection (#8993)."""

from __future__ import annotations

import textwrap
from pathlib import Path
from unittest.mock import patch

from issuesmith.flaky_tests import FlakyTestCase
from issuesmith.gates.command import CommandStartError, CommandTestsGate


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


def test_out_of_scope_passes_diagnostic_is_flaky(tmp_path: Path) -> None:
    """AC-1 — out-of-scope flake becomes warn + flaky_tests."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=["src/in_scope.py"]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=[]),
    ):
        violations = gate.check("", [])

    assert len([v for v in violations if v.rule_id == "tests.flaky"]) == 1
    assert not [v for v in violations if v.rule_id == "tests.junit_failure"]
    assert gate.flaky_tests == [FlakyTestCase(test_id="C::t", file="tests/out_scope.py")]


def test_out_of_scope_still_fails_after_diagnostic(tmp_path: Path) -> None:
    """AC-2 — diagnostic still failing returns junit_failure."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", return_value=["C::t"]),
    ):
        violations = gate.check("", [])

    assert gate.flaky_tests == []
    fails = [v for v in violations if v.rule_id == "tests.junit_failure"]
    assert len(fails) == 1
    assert fails[0].location == "C::t"


def test_in_scope_only_skips_diagnostic(tmp_path: Path) -> None:
    """AC-3 — in-scope failures do not run diagnostic."""
    root = tmp_path
    gate = _gate(
        root,
        _junit_writer(cases=[("C", "t", "tests/in_scope.py")]),
        allow_paths=["tests/in_scope.py"],
    )
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope") as diagnostic,
    ):
        violations = gate.check("", [])

    diagnostic.assert_not_called()
    assert [v.rule_id for v in violations] == ["tests.junit_failure"]


def test_mixed_scope_diagnostic_targets_outside_only(tmp_path: Path) -> None:
    """AC-4 — in-scope stays failing; diagnostic only out-of-scope."""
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
    captured: list[FlakyTestCase] = []

    def fake_diagnose(cases: list[FlakyTestCase]) -> list[str]:
        captured.extend(cases)
        return []

    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", side_effect=fake_diagnose),
    ):
        violations = gate.check("", [])

    assert captured == [FlakyTestCase(test_id="C::out", file="tests/out_scope.py")]
    assert sum(v.rule_id == "tests.junit_failure" for v in violations) == 1
    assert sum(v.rule_id == "tests.flaky" for v in violations) == 1


def test_diagnostic_called_once_for_many_out_of_scope(tmp_path: Path) -> None:
    """AC-5 — one diagnostic run per check for many out-of-scope IDs."""
    root = tmp_path
    gate = _gate(
        root,
        _junit_writer(
            cases=[
                ("C", "a", "tests/a.py"),
                ("C", "b", "tests/b.py"),
            ],
        ),
    )
    calls = {"n": 0}

    def fake_diagnose(cases: list[FlakyTestCase]) -> list[str]:
        calls["n"] += 1
        return sorted(c.test_id for c in cases)

    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_diagnose_out_of_scope", side_effect=fake_diagnose),
    ):
        gate.check("", [])

    assert calls["n"] == 1


def test_missing_junit_file_skips_diagnostic(tmp_path: Path) -> None:
    """AC-6 — missing/invalid file attribute fails without diagnostic."""
    root = tmp_path
    gate = _gate(
        root,
        _junit_writer(cases=[("C", "t", "tests/out_scope.py")]),
    )
    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch("issuesmith.gates.command.read_junit_failed_files", return_value={}),
        patch.object(gate, "_diagnose_out_of_scope") as diagnostic,
    ):
        violations = gate.check("", [])

    diagnostic.assert_not_called()
    assert [v.rule_id for v in violations] == ["tests.junit_failure"]


def test_diagnostic_start_failure_returns_junit_failure(tmp_path: Path) -> None:
    """AC-7 — diagnostic start failure keeps junit_failure."""
    root = tmp_path
    gate = _gate(root, _junit_writer(cases=[("C", "t", "tests/out_scope.py")]))

    def fake_run(*, extra_env=None, prepare_report=True):
        if extra_env:
            raise CommandStartError("nope")
        from issuesmith.gates.command import run_command

        return run_command(root, gate._command)

    with (
        patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()),
        patch("issuesmith.gates.worktree.changed_files", return_value=[]),
        patch.object(gate, "_run_cmd", side_effect=fake_run),
    ):
        violations = gate.check("", [])

    assert gate.flaky_tests == []
    assert [v.rule_id for v in violations] == ["tests.junit_failure"]


def test_diagnostic_env_json_sorted(tmp_path: Path) -> None:
    """Diagnostic path sets ISSUESMITH_FAILED_JUNIT_CASES for selected cases."""
    root = tmp_path
    gate = _gate(root, ["true"])
    cases = [
        FlakyTestCase(test_id="Z::b", file="tests/z.py"),
        FlakyTestCase(test_id="A::a", file="tests/a.py"),
    ]
    seen: dict[str, str] = {}

    def capture(*, extra_env=None, prepare_report=True):
        if extra_env:
            seen.update(extra_env)
            report = root / "reports/junit.xml"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                '<testsuites><testcase classname="A" name="a" file="tests/a.py"/>'
                '<testcase classname="Z" name="b" file="tests/z.py"/></testsuites>',
                encoding="utf-8",
            )
            return (0, "")
        return (1, "")

    with patch.object(gate, "_run_cmd", side_effect=capture):
        still = gate._diagnose_out_of_scope(cases)

    assert still == []
    assert seen["ISSUESMITH_FAILED_JUNIT_CASES"] == (
        '[{"id":"A::a","file":"tests/a.py"},{"id":"Z::b","file":"tests/z.py"}]'
    )


def test_diagnostic_success_without_report_fails_closed(tmp_path: Path) -> None:
    """AC-7 — a successful command without a readable report is inconclusive."""
    gate = _gate(tmp_path, ["true"])
    cases = [FlakyTestCase(test_id="C::t", file="tests/out_scope.py")]

    with patch.object(gate, "_run_cmd", return_value=(0, "")):
        still_failing = gate._diagnose_out_of_scope(cases)

    assert still_failing == ["C::t"]


def test_diagnostic_malformed_report_fails_closed(tmp_path: Path) -> None:
    """AC-7 — malformed diagnostic XML is inconclusive and is not retried."""
    gate = _gate(tmp_path, ["true"])
    cases = [FlakyTestCase(test_id="C::t", file="tests/out_scope.py")]
    calls = 0

    def run_once(*, extra_env=None, prepare_report=True):
        nonlocal calls
        calls += 1
        report = tmp_path / "reports/junit.xml"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("not xml", encoding="utf-8")
        return (1, "")

    with patch.object(gate, "_run_cmd", side_effect=run_once):
        still_failing = gate._diagnose_out_of_scope(cases)

    assert still_failing == ["C::t"]
    assert calls == 1


def test_diagnostic_lost_id_file_mapping_fails_closed(tmp_path: Path) -> None:
    """AC-7 — a diagnostic report with a changed file mapping is inconclusive."""
    gate = _gate(tmp_path, ["true"])
    cases = [FlakyTestCase(test_id="C::t", file="tests/out_scope.py")]

    def write_mismatched_report(*, extra_env=None, prepare_report=True):
        report = tmp_path / "reports/junit.xml"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            '<testsuites><testcase classname="C" name="t" '
            'file="tests/different.py"/></testsuites>',
            encoding="utf-8",
        )
        return (0, "")

    with patch.object(gate, "_run_cmd", side_effect=write_mismatched_report):
        still_failing = gate._diagnose_out_of_scope(cases)

    assert still_failing == ["C::t"]
