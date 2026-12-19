"""Command-driven lint/tests gates via target declaration (refs #8228, #8372)."""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.command import CommandLintGate, CommandStartError
from issuesmith.gates.worktree import WORKTREE_GATES
from issuesmith.target_checks import CHECKS_RELPATH


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _setup_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin"
    clone = tmp_path / "clone"
    origin.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "T")
    (origin / "README.md").write_text("init\n", encoding="utf-8")
    _git(origin, "add", "README.md")
    _git(origin, "commit", "-m", "init")
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "T")
    return origin, clone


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
        yaml.safe_dump({"repo": "example/repo"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _prefix_path(bindir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PATH",
        f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
    )


@pytest.fixture()
def command_repo(tmp_path: Path) -> tuple[Path, Path]:
    return _setup_repo(tmp_path)


def test_declared_lint_command_failure(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declared lint command runs instead of built-in ruff."""
    _origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "lint.sh",
        """\
        #!/bin/sh
        echo lint failed
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    _write_checks(clone, {"lint": {"command": [str(tools / "lint.sh")]}})
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert "lint failed" in violations[0].message


def test_declared_test_command_failure_is_violation(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8372 AC5 — declared test command failure is tests.command_failure."""
    _origin, clone = command_repo
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, {"test": {"command": ["sh", "-c", "exit 1"]}})
    gate = WORKTREE_GATES["tests"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.command_failure"


def test_junit_report_ignores_failures_preexisting_on_base(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JUnit baseline filters preexisting failures on declared test command."""
    origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "junit.sh",
        """\
        #!/bin/sh
        mkdir -p reports
        if [ -f .emit_t2 ]; then
          cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="S" name="T1"><failure/></testcase>
        <testcase classname="S" name="T2"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        else
          cat > reports/junit.xml <<'EOF'
        <?xml version="1.0"?>
        <testsuites><testsuite>
        <testcase classname="S" name="T1"><failure/></testcase>
        </testsuite></testsuites>
        EOF
        fi
        exit 1
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    _write_checks(
        clone,
        {
            "test": {
                "command": [str(tools / "junit.sh")],
                "report": "junit",
                "report_path": "reports/junit.xml",
            },
        },
    )
    _git(origin, "checkout", "main")
    _git(clone, "fetch", "origin")
    _git(clone, "merge", "origin/main")
    (clone / ".emit_t2").write_text("1\n", encoding="utf-8")
    _git(clone, "add", ".emit_t2")
    _git(clone, "commit", "-m", "enable t2")

    gate = WORKTREE_GATES["tests"](clone, [], "main")
    violations = gate.check("", [])
    failures = [v for v in violations if v.rule_id == "tests.junit_failure"]
    assert len(failures) == 1
    assert failures[0].location == "S::T2"


def test_lint_fix_command_runs_once_then_check_passes(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declared lint fix_command auto-fixes once."""
    _origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "lint.sh",
        """\
        #!/bin/sh
        if [ ! -f .fixed ]; then
          echo broken
          exit 1
        fi
        exit 0
        """,
    )
    _install_script(
        tmp_path,
        "lint-fix.sh",
        """\
        #!/bin/sh
        touch .fixed
        exit 0
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    _write_checks(
        clone,
        {
            "lint": {
                "command": [str(tools / "lint.sh")],
                "fix_command": [str(tools / "lint-fix.sh")],
            },
        },
    )
    from issuesmith.gates.base import ContractInput

    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert violations[0].auto_fixable is True
    gate.fix(ContractInput(body=""))
    assert gate.check("", []) == []


def test_lint_fix_without_effect_raises_incomplete(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10366 AC1 — fix_command succeeds but lint still fails."""
    _origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "lint.sh",
        """\
        #!/bin/sh
        cat state.txt
        exit 1
        """,
    )
    _install_script(
        tmp_path,
        "fix.sh",
        """\
        #!/bin/sh
        echo after-fix > state.txt
        exit 0
        """,
    )
    (clone / "state.txt").write_text("before-fix\n", encoding="utf-8")
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    from issuesmith.gates.base import ContractInput
    from issuesmith.repair import AutoFixIncomplete

    gate = CommandLintGate(
        clone,
        [str(tools / "lint.sh")],
        [str(tools / "fix.sh")],
    )
    with pytest.raises(AutoFixIncomplete) as raised:
        gate.fix(ContractInput(body=""))
    remaining = raised.value.remaining
    assert len(remaining) == 1
    assert remaining[0].rule_id == "lint.command_failure"
    assert remaining[0].auto_fixable is False
    assert "after-fix" in remaining[0].message
    assert "before-fix" not in remaining[0].message


def test_lint_fix_command_failure_raises_incomplete(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10366 AC2 — fix_command exits non-zero while lint still fails."""
    _origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "lint.sh",
        """\
        #!/bin/sh
        echo broken
        exit 1
        """,
    )
    _install_script(
        tmp_path,
        "fix.sh",
        """\
        #!/bin/sh
        echo fix crashed
        exit 3
        """,
    )
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    from issuesmith.gates.base import ContractInput
    from issuesmith.repair import AutoFixIncomplete

    gate = CommandLintGate(
        clone,
        [str(tools / "lint.sh")],
        [str(tools / "fix.sh")],
    )
    with pytest.raises(AutoFixIncomplete) as raised:
        gate.fix(ContractInput(body=""))
    remaining = raised.value.remaining
    assert len(remaining) == 1
    assert remaining[0].rule_id == "lint.command_failure"
    assert remaining[0].auto_fixable is False


def test_missing_executable_raises_command_start_error(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing command raises CommandStartError."""
    _origin, clone = command_repo
    missing = tmp_path / "no-such-lint-tool"
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, {"lint": {"command": [str(missing)]}})
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    with pytest.raises(CommandStartError):
        gate.check("", [])

    _write_checks(clone, {"test": {"command": [str(missing)]}})
    gate2 = WORKTREE_GATES["tests"](clone, [], "main")
    with pytest.raises(CommandStartError):
        gate2.check("", [])


def test_lint_command_success_returns_empty(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _origin, clone = command_repo
    tools = _install_script(tmp_path, "ok.sh", "#!/bin/sh\nexit 0\n")
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    gate = CommandLintGate(clone, [str(tools / "ok.sh")])
    assert gate.check("", []) == []
