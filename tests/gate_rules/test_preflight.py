import json
import tempfile
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

import issuesmith.gate_rules  # noqa: F401 - populates issuesmith.gate_registry.GATE_REGISTRY
import issuesmith.gates as gates_mod
from issuesmith.cli import _run_gate_preflight
from issuesmith.config import reset_config_cache
from issuesmith.gate_registry import GATE_REGISTRY, Violation
from issuesmith.gates import GateEntry
from issuesmith.ops.preflight import _check_upstream_apis, check_post_merge, main


@pytest.fixture(autouse=True)
def _clear_config():
    reset_config_cache()
    yield
    reset_config_cache()


def run_preflight_direct(argv):
    with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
        rc = _run_gate_preflight(argv)
        return mock_stdout.getvalue(), rc


def _write_config(tmp_path, monkeypatch, payload: dict) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _body_file(tmp_path) -> str:
    path = tmp_path / "body.md"
    path.write_text("## Overview\nminimal body\n", encoding="utf-8")
    return str(path)


def _issue_gate_factory(gate_id: str, *, on_check):
    class _Gate:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            on_check(gate_id, body, labels)
            return []

    return GateEntry(input_kind="issue", build=lambda _ctx: _Gate())


def _violating_gate_factory(gate_id: str, *, severity: str):
    class _Gate:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            return [
                Violation(
                    rule_id=f"{gate_id}.fail",
                    severity=severity,
                    message="boom",
                    location=None,
                    auto_fixable=False,
                    fix_hint=None,
                )
            ]

    return GateEntry(input_kind="issue", build=lambda _ctx: _Gate())


def _exploding_build_gate():
    def _build(_ctx):
        raise RuntimeError("build failed")

    return GateEntry(input_kind="issue", build=_build)


def _worktree_gate_factory(gate_id: str):
    class _Gate:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            return []

    return GateEntry(input_kind="worktree", build=lambda _ctx: _Gate())




def test_known_gate_outputs_json_array():
    class NoopRule:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            return []

    GATE_REGISTRY["_test_noop"] = NoopRule
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("test body")
            body_path = f.name

        output, rc = run_preflight_direct(["--gate", "_test_noop", "--body-file", body_path])
        assert rc == 0
        result = json.loads(output)
        assert isinstance(result, list)
    finally:
        GATE_REGISTRY.pop("_test_noop", None)
        Path(body_path).unlink(missing_ok=True)


def test_gate_with_labels_file():
    received = {}

    class CapturingRule:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            received["body"] = body
            received["labels"] = labels
            return []

    GATE_REGISTRY["_test_capture"] = CapturingRule
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("body content")
            body_path = f.name

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("label-a\nlabel-b\n")
            labels_path = f.name

        output, rc = run_preflight_direct([
            "--gate", "_test_capture",
            "--body-file", body_path,
            "--labels-file", labels_path,
        ])
        assert rc == 0
        result = json.loads(output)
        assert isinstance(result, list)
        assert received["body"] == "body content"
        assert received["labels"] == ["label-a", "label-b"]
    finally:
        GATE_REGISTRY.pop("_test_capture", None)
        Path(body_path).unlink(missing_ok=True)
        Path(labels_path).unlink(missing_ok=True)


def test_upstream_apis_failure_does_not_mention_pin(monkeypatch):
    """Refs sumipan/issuesmith#7744: upstream API failure hints install, not pin bump."""
    monkeypatch.setattr(
        "issuesmith.ops.preflight.missing_upstream_apis",
        lambda: ["ghdag.SomeApi"],
    )
    ok, msg = _check_upstream_apis()
    assert ok is False
    assert "ghdag.SomeApi" in msg
    assert "pin" not in msg.lower()


def test_check_post_merge_tag_fails_with_recovery_command():
    with patch("issuesmith.ops.preflight.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        results = check_post_merge(
            [{"kind": "tag", "repo": "sumipan/issuesmith", "tag": "v0.1.0"}]
        )
    assert len(results) == 1
    ok, msg = results[0]
    assert ok is False
    assert "git tag v0.1.0" in msg


def test_doctor_output_names_no_consumer_package(capsys):
    """refs #7080: doctor JSON must not name a specific consumer package."""
    main(as_json=True)
    out = capsys.readouterr().out
    assert "mltgnt" not in out


def test_direct_ghdag_pin_does_not_fail_doctor(tmp_path, monkeypatch, capsys):
    """refs #7080: a direct ghdag pin in pyproject.toml is not a doctor failure."""
    pyproject = """\
[project]
name = "fake"
version = "0.0.0"
dependencies = [
  "ghdag @ git+https://github.com/sumipan/ghdag.git@v0.141.0",
]
"""
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    reset_config_cache()
    try:
        main(as_json=True)
        rows = json.loads(capsys.readouterr().out)
        for row in rows:
            assert "ghdag pin" not in str(row.get("detail", "")).lower()
    finally:
        reset_config_cache()


def test_check_post_merge_stable_install_fails_with_recovery_command():
    with patch("issuesmith.ops.preflight.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="Name: issuesmith\nEditable project location: /wrong/path\n",
            stderr="",
        )
        results = check_post_merge(
            [
                {
                    "kind": "stable_install",
                    "repo": "sumipan/issuesmith",
                    "path": "/var/tmp/issuesmith",
                }
            ]
        )
    assert len(results) == 1
    ok, msg = results[0]
    assert ok is False
    assert "pip install -e" in msg
    assert "/var/tmp/issuesmith" in msg


def test_step_runs_issue_gates_in_order_and_skips_others(tmp_path, monkeypatch):
    """refs #8224 AC-1: issue gates run in requires order; worktree and deps are skipped."""
    calls: list[str] = []

    def on_check(gate_id, _body, _labels):
        calls.append(gate_id)

    for gate_id in ("ac_format", "design_lint"):
        monkeypatch.setitem(
            gates_mod.GATE_REGISTRY,
            gate_id,
            _issue_gate_factory(gate_id, on_check=on_check),
        )
    monkeypatch.setitem(
        gates_mod.GATE_REGISTRY,
        "scope",
        _worktree_gate_factory("scope"),
    )
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "preflight_probe": {
                    "requires": ["ac_format", "scope", "deps", "design_lint"],
                }
            },
        },
    )
    body_path = _body_file(tmp_path)
    output, rc = run_preflight_direct(
        ["--step", "preflight_probe", "--body-file", body_path]
    )
    assert rc == 0
    payload = json.loads(output)
    assert payload["step"] == "preflight_probe"
    assert calls == ["ac_format", "design_lint"]
    assert payload["skipped"] == ["scope", "deps"]


def test_step_exit_1_on_fail_violation(tmp_path, monkeypatch):
    """refs #8224 AC-2: exit 1 when any violation has severity fail."""
    monkeypatch.setitem(
        gates_mod.GATE_REGISTRY,
        "ac_format",
        _violating_gate_factory("ac_format", severity="fail"),
    )
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {"s1": {"requires": ["ac_format"]}},
        },
    )
    _, rc = run_preflight_direct(
        ["--step", "s1", "--body-file", _body_file(tmp_path)]
    )
    assert rc == 1


def test_step_exit_0_without_fail_violation(tmp_path, monkeypatch):
    """refs #8224 AC-3: warn-only violations keep exit 0."""
    monkeypatch.setitem(
        gates_mod.GATE_REGISTRY,
        "design_lint",
        _violating_gate_factory("design_lint", severity="warn"),
    )
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {"s1": {"requires": ["design_lint"]}},
        },
    )
    output, rc = run_preflight_direct(
        ["--step", "s1", "--body-file", _body_file(tmp_path)]
    )
    assert rc == 0
    payload = json.loads(output)
    assert len(payload["violations"]) == 1
    assert payload["violations"][0]["severity"] == "warn"


def test_step_violation_has_gate(tmp_path, monkeypatch):
    """refs #8224 AC-4: each violation includes the gate id that produced it."""
    for gate_id in ("lint", "tests"):
        monkeypatch.setitem(
            gates_mod.GATE_REGISTRY,
            gate_id,
            _violating_gate_factory(gate_id, severity="fail"),
        )
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {
                "s1": {
                    "module": "issuesmith.steps.foo",
                    "input_kind": "worktree",
                    "requires": ["lint", "tests"],
                }
            },
        },
    )
    output, _rc = run_preflight_direct(
        ["--step", "s1", "--body-file", _body_file(tmp_path)]
    )
    payload = json.loads(output)
    assert {v["gate"] for v in payload["violations"]} == {
        "lint",
        "tests",
    }


def test_step_gate_error_becomes_violation(tmp_path, monkeypatch):
    """refs #8224 AC-5: build failures become host_gate_error and later gates still run."""
    calls: list[str] = []

    monkeypatch.setitem(
        gates_mod.GATE_REGISTRY,
        "ac_format",
        _exploding_build_gate(),
    )
    monkeypatch.setitem(
        gates_mod.GATE_REGISTRY,
        "design_lint",
        _issue_gate_factory("design_lint", on_check=lambda gid, *_a: calls.append(gid)),
    )
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {"s1": {"requires": ["ac_format", "design_lint"]}},
        },
    )
    output, rc = run_preflight_direct(
        ["--step", "s1", "--body-file", _body_file(tmp_path)]
    )
    assert rc == 1
    payload = json.loads(output)
    errors = [v for v in payload["violations"] if v["rule_id"] == "step_verify.host_gate_error"]
    assert len(errors) == 1
    assert errors[0]["gate"] == "ac_format"
    assert calls == ["design_lint"]


def test_step_and_gate_together_is_usage_error(tmp_path):
    """refs #8224 AC-6: --gate and --step together exit 2 with empty stdout."""
    body_path = _body_file(tmp_path)
    with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
        with redirect_stderr(StringIO()):
            rc = _run_gate_preflight(
                ["--gate", "cp1", "--step", "p1", "--body-file", body_path]
            )
    assert rc == 2
    assert mock_stdout.getvalue() == ""


def test_neither_step_nor_gate_is_usage_error(tmp_path):
    """refs #8224 AC-7: missing --gate/--step exits 2 with empty stdout."""
    body_path = _body_file(tmp_path)
    with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
        with redirect_stderr(StringIO()):
            rc = _run_gate_preflight(["--body-file", body_path])
    assert rc == 2
    assert mock_stdout.getvalue() == ""


def test_unknown_step_is_usage_error(tmp_path, monkeypatch, capsys):
    """refs #8224 AC-8: unknown step id is INVALID_VALUE on stderr."""
    _write_config(tmp_path, monkeypatch, {"repo": "example/app", "steps": {}})
    with patch("sys.stdout", new_callable=StringIO):
        rc = _run_gate_preflight(
            ["--step", "missing_step", "--body-file", _body_file(tmp_path)]
        )
    assert rc == 2
    assert "error[INVALID_VALUE]" in capsys.readouterr().err


def test_step_with_empty_requires(tmp_path, monkeypatch):
    """refs #8224 AC-9: empty requires yields empty violations and skipped."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "steps": {"empty_step": {"requires": []}},
        },
    )
    output, rc = run_preflight_direct(
        ["--step", "empty_step", "--body-file", _body_file(tmp_path)]
    )
    assert rc == 0
    assert json.loads(output) == {
        "step": "empty_step",
        "violations": [],
        "skipped": [],
    }


def test_gate_exit_1_on_fail_violation(tmp_path):
    """refs #9804 AC1: --gate exits 1 when a violation has severity fail."""
    class FailingRule:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            return [
                Violation(
                    rule_id="_test_rule.fail",
                    severity="fail",
                    message="nope",
                    location=None,
                    auto_fixable=False,
                    fix_hint=None,
                )
            ]

    GATE_REGISTRY["_test_fail_rule"] = FailingRule
    try:
        body_path = _body_file(tmp_path)
        output, rc = run_preflight_direct(
            ["--gate", "_test_fail_rule", "--body-file", body_path]
        )
        assert rc == 1
        result = json.loads(output)
        assert isinstance(result, list)
        assert len(result) == 1
        assert "gate" not in result[0]
        assert result[0]["severity"] == "fail"
    finally:
        GATE_REGISTRY.pop("_test_fail_rule", None)


def test_gate_exit_0_without_fail_violation(tmp_path):
    """refs #9804 AC2: warn-only violations keep --gate exit 0."""
    class WarnRule:
        def check(self, body: str, labels: list[str]) -> list[Violation]:
            return [
                Violation(
                    rule_id="_test_rule.warn",
                    severity="warn",
                    message="heads up",
                    location=None,
                    auto_fixable=False,
                    fix_hint=None,
                )
            ]

    GATE_REGISTRY["_test_warn_rule"] = WarnRule
    try:
        body_path = _body_file(tmp_path)
        output, rc = run_preflight_direct(
            ["--gate", "_test_warn_rule", "--body-file", body_path]
        )
        assert rc == 0
        result = json.loads(output)
        assert len(result) == 1
        assert result[0]["severity"] == "warn"
    finally:
        GATE_REGISTRY.pop("_test_warn_rule", None)
