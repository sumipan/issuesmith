"""CommandTestsGate derived allow_paths (#3756, #8434)."""

from __future__ import annotations

import os
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.command import CommandTestsGate
from issuesmith.gates.worktree import WORKTREE_GATES, derive_test_allow_paths
from issuesmith.target_checks import CHECKS_RELPATH
from tests.test_derived_allow_paths import (
    _MOD_BASE,
    _MOD_CHANGED,
    _TEST_UNRELATED,
    _TEST_USES_MOD,
    _commit_all,
    _make_repo,
    _write,
)


@pytest.fixture()
def mod_repo(tmp_path: Path) -> Path:
    clone = _make_repo(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/mod.py": _MOD_BASE,
        "tests/test_uses_mod.py": _TEST_USES_MOD,
        "tests/test_unrelated.py": _TEST_UNRELATED,
    })
    _write(clone, {"src/pkg/mod.py": _MOD_CHANGED})
    _commit_all(clone, "change mod")
    return clone


def _install_script(tmp_path: Path, name: str, body: str) -> Path:
    bindir = tmp_path / "tools"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return bindir


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _load_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "derived_allow": {"enabled": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _prefix_path(bindir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PATH",
        f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
    )


def test_already_allowed_test_not_derived(mod_repo: Path) -> None:
    derived = derive_test_allow_paths(
        mod_repo,
        "main",
        ["tests/test_uses_mod.py::test_total"],
        ["src/pkg/mod.py"],
        ["src/pkg/mod.py", "tests/test_*.py"],
    )
    assert derived == []


def test_non_tests_file_not_derived(tmp_path: Path) -> None:
    clone = _make_repo(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/mod.py": _MOD_BASE,
        "checks/test_uses_mod.py": _TEST_USES_MOD,
    })
    _write(clone, {"src/pkg/mod.py": _MOD_CHANGED})
    _commit_all(clone)
    derived = derive_test_allow_paths(
        clone,
        "main",
        ["checks/test_uses_mod.py::test_total"],
        ["src/pkg/mod.py"],
        ["src/pkg/mod.py"],
    )
    assert derived == []


def test_command_gate_junit_sets_derived_allow_paths(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New JUnit failure referencing a changed file yields derived_allow_paths."""
    tools = _install_script(
        tmp_path,
        "junit.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="tests/test_uses_mod.py" name="test_total"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    _write_checks(
        mod_repo,
        {
            "test": {
                "command": [str(tools / "junit.sh")],
                "report": "junit",
                "report_path": "reports/junit.xml",
            },
        },
    )
    gate = WORKTREE_GATES["tests"](mod_repo, ["src/pkg/mod.py"], "main")
    assert isinstance(gate, CommandTestsGate)
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == ["tests/test_uses_mod.py"]
    assert violations[0].rule_id == "tests.junit_failure"
    assert "derived_allow: tests/test_uses_mod.py" in (violations[0].fix_hint or "")


def test_baseline_unavailable_yields_empty_derived(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _install_script(
        tmp_path,
        "junit.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="tests/test_uses_mod.py" name="test_total"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=None):
        gate = CommandTestsGate(
            mod_repo,
            "main",
            [str(tools / "junit.sh")],
            report="junit",
            report_path="reports/junit.xml",
            allow_paths=["src/pkg/mod.py"],
        )
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == []
