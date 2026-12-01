"""CommandTestsGate derived allow_paths (#3756, #8434)."""

from __future__ import annotations

import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.command import CommandTestsGate
from issuesmith.gates.worktree import WORKTREE_GATES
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

_LEDGER = "tests/conventions/known_policy.txt"
_LEDGER_BASE = "alpha\nbeta\ngamma\n"
_POLICY_TEST = (
    "from pathlib import Path\n\n"
    "ROOT = Path(__file__).resolve().parents[2]\n\n\n"
    "def test_policy():\n"
    "    found = sorted(p.stem for p in (ROOT / 'src' / 'pkg').glob('*.py')\n"
    "                   if p.stem != '__init__')\n"
    "    known = sorted((Path(__file__).parent / 'known_policy.txt').read_text().split())\n"
    "    assert found == known\n"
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


@pytest.fixture()
def policy_repo(tmp_path: Path) -> Path:
    clone = _make_repo(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/alpha.py": "",
        "src/pkg/beta.py": "",
        "src/pkg/gamma.py": "",
        _LEDGER: _LEDGER_BASE,
        "tests/conventions/test_policy.py": _POLICY_TEST,
        "tests/test_other.py": _TEST_UNRELATED,
    })
    from tests.test_derived_allow_paths import _git

    _git(clone, "rm", "-q", "src/pkg/gamma.py")
    _commit_all(clone, "remove gamma")
    return clone


def _load_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "derived_allow": {"enabled": enabled},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _write_checks(worktree: Path, command: list[str]) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({
            "test": {
                "command": command,
                "report": "junit",
                "report_path": "reports/junit.xml",
            },
        }, sort_keys=False),
        encoding="utf-8",
    )


def _junit_command(
    *,
    classname: str,
    name: str,
    file: str | None = "...",
) -> list[str]:
    """Build a test command that writes JUnit XML and exits 1."""
    attrs = f'classname="{classname}" name="{name}"'
    if file is not None:
        attrs += f' file="{file}"'
    body = textwrap.dedent(
        f"""\
        import pathlib
        pathlib.Path("reports").mkdir(exist_ok=True)
        pathlib.Path("reports/junit.xml").write_text(
            '<?xml version="1.0"?>\\n'
            '<testsuites><testsuite>\\n'
            '<testcase {attrs}><failure/></testcase>\\n'
            '</testsuite></testsuites>\\n',
            encoding="utf-8",
        )
        raise SystemExit(1)
        """
    )
    return ["python3", "-c", body]


def _pass_command() -> list[str]:
    return ["python3", "-c", "raise SystemExit(0)"]


def test_new_failure_file_is_derived(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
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
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == ["tests/test_uses_mod.py"]
    assert violations[0].fix_hint == "Fix failing tests before proceeding"
    assert "derived_allow:" not in (violations[0].fix_hint or "")


def test_preexisting_failure_file_is_not_derived(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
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
    func_id = "ignored::test_total"
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value={func_id}):
        violations = gate.check("", [])
    assert violations == []
    assert gate.derived_allow_paths == []


def test_testcase_without_file_is_not_derived(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
    _write_checks(
        mod_repo,
        _junit_command(
            classname="tests/test_uses_mod.py",
            name="test_total",
            file=None,
        ),
    )
    gate = WORKTREE_GATES["tests"](mod_repo, ["src/pkg/mod.py"], "main")
    assert isinstance(gate, CommandTestsGate)
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == []


def test_file_in_allow_paths_is_not_derived(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
    _write_checks(
        mod_repo,
        _junit_command(
            classname="ignored",
            name="test_total",
            file="tests/test_uses_mod.py",
        ),
    )
    gate = WORKTREE_GATES["tests"](
        mod_repo,
        ["src/pkg/mod.py", "tests/test_uses_mod.py"],
        "main",
    )
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == []


def test_disabled_derives_nothing(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch, enabled=False)
    _write_checks(
        mod_repo,
        _junit_command(
            classname="ignored",
            name="test_total",
            file="tests/test_uses_mod.py",
        ),
    )
    gate = WORKTREE_GATES["tests"](mod_repo, ["src/pkg/mod.py"], "main")
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert gate.derived_allow_paths == []


def test_ledger_beside_failing_test_is_derived(
    policy_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
    _write_checks(
        policy_repo,
        _junit_command(
            classname="ignored",
            name="test_policy",
            file="tests/conventions/test_policy.py",
        ),
    )
    gate = WORKTREE_GATES["tests"](policy_repo, ["src/pkg/gamma.py"], "main")
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        violations = gate.check("", [])
    assert violations
    assert _LEDGER in gate.derived_allow_paths


def test_check_resets_derived_on_pass(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
    failing = _junit_command(
        classname="ignored",
        name="test_total",
        file="tests/test_uses_mod.py",
    )
    passing = _pass_command()
    _write_checks(mod_repo, failing)
    gate = WORKTREE_GATES["tests"](mod_repo, ["src/pkg/mod.py"], "main")
    assert isinstance(gate, CommandTestsGate)
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=frozenset()):
        gate.check("", [])
    assert gate.derived_allow_paths
    _write_checks(mod_repo, passing)
    gate.check("", [])
    assert gate.derived_allow_paths == []


def test_baseline_unavailable_derives_new_failures(
    mod_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_config(tmp_path, monkeypatch)
    _write_checks(
        mod_repo,
        _junit_command(
            classname="ignored",
            name="test_total",
            file="tests/test_uses_mod.py",
        ),
    )
    gate = CommandTestsGate(
        mod_repo,
        "main",
        _junit_command(classname="x", name="test_total", file="tests/test_uses_mod.py"),
        report="junit",
        report_path="reports/junit.xml",
        allow_paths=["src/pkg/mod.py"],
    )
    with patch("issuesmith.gates.command._baseline_junit_failed", return_value=None):
        violations = gate.check("", [])
    assert violations
    assert "baseline unavailable" in violations[0].message
    assert gate.derived_allow_paths == ["tests/test_uses_mod.py"]
