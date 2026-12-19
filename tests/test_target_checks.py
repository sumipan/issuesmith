"""Target-repo checks declaration (.issuesmith/checks.yaml) for lint/tests gates (refs #8228)."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates import GateBuildError
from issuesmith.gates.command import CommandLintGate, CommandTestsGate
from issuesmith.gates.worktree import WORKTREE_GATES
from issuesmith.target_checks import (
    CHECKS_RELPATH,
    SkippedGate,
    TargetChecksError,
    load_target_checks,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _setup_repo(tmp_path: Path) -> Path:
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
    return clone


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _commit_checks_on_origin(origin: Path, clone: Path, data: dict) -> None:
    _write_checks(origin, data)
    _git(origin, "add", CHECKS_RELPATH.as_posix())
    _git(origin, "commit", "-m", "checks on origin")
    _git(clone, "fetch", "origin")


def _load_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict) -> None:
    base = {
        "repo": "example/repo",
        "phases": [
            {
                "name": "develop",
                "role": "implementation",
                "entry_step": "prepare",
                "handler": "develop",
            }
        ],
    }
    base.update(extra)
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(base), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


@pytest.fixture()
def declared_worktree(tmp_path: Path) -> Path:
    return _setup_repo(tmp_path)


def test_declared_test_command_runs(
    declared_worktree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8228 — declared test command runs without tests/ or host tests.command."""
    _load_config(
        tmp_path,
        monkeypatch,
        {"tests": {"command": ["/bin/sh", "-c", "exit 0"]}},
    )
    _write_checks(
        declared_worktree,
        {"test": {"command": ["sh", "-c", "exit 1"]}},
    )
    gate = WORKTREE_GATES["tests"](declared_worktree, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.command_failure"


def test_declared_lint_command_runs(
    declared_worktree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8228 — declared lint command becomes CommandLintGate with lint.command_failure."""
    _load_config(
        tmp_path,
        monkeypatch,
        {"lint": {"command": ["/bin/sh", "-c", "exit 0"]}},
    )
    _write_checks(
        declared_worktree,
        {"lint": {"command": ["sh", "-c", "exit 1"]}},
    )
    gate = WORKTREE_GATES["lint"](declared_worktree, [], "main")
    assert isinstance(gate, CommandLintGate)
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"


def test_empty_declaration_skips_lint_and_tests(
    declared_worktree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #8228 — empty command lists skip ruff/pytest and log target_declares_none."""
    _write_checks(
        declared_worktree,
        {"lint": {"command": []}, "test": {"command": []}},
    )
    lint_gate = WORKTREE_GATES["lint"](declared_worktree, [], "main")
    tests_gate = WORKTREE_GATES["tests"](declared_worktree, [], "main")
    assert lint_gate.check("", []) == []
    assert tests_gate.check("", []) == []
    err = capsys.readouterr().err
    assert "[lint] skipped (reason=target_declares_none)" in err
    assert "[tests] skipped (reason=target_declares_none)" in err


def test_no_declaration_skips_lint_and_tests(
    declared_worktree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #8350 AC1 — no declaration and no host commands skip lint and tests."""
    (declared_worktree / "src").mkdir()
    (declared_worktree / "src" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    (declared_worktree / "tests").mkdir()
    (declared_worktree / "tests" / "test_sample.py").write_text(
        "from src import sample\n\n\ndef test_value():\n    assert sample.VALUE == 1\n",
        encoding="utf-8",
    )
    _load_config(tmp_path, monkeypatch, {})
    lint_gate = WORKTREE_GATES["lint"](declared_worktree, [], "main")
    tests_gate = WORKTREE_GATES["tests"](declared_worktree, [], "main")
    assert isinstance(lint_gate, SkippedGate)
    assert isinstance(tests_gate, SkippedGate)
    assert lint_gate.check("", []) == []
    assert tests_gate.check("", []) == []
    err = capsys.readouterr().err
    assert "[lint] skipped (reason=no_declaration)" in err
    assert "[tests] skipped (reason=no_declaration)" in err


def test_invalid_declaration_raises_config_error(declared_worktree: Path) -> None:
    """Refs #8228 — bad keys or command shapes raise CONFIG_ERROR / GateBuildError."""
    _write_checks(declared_worktree, {"test": {"cmd": ["make"]}})
    with pytest.raises(TargetChecksError) as load_exc:
        load_target_checks(declared_worktree)
    assert load_exc.value.code == "CONFIG_ERROR"
    assert load_exc.value.hint

    _write_checks(declared_worktree, {"test": {"command": "make test"}})
    with pytest.raises(TargetChecksError):
        load_target_checks(declared_worktree)

    _write_checks(declared_worktree, {"test": {"cmd": ["make"]}})
    with pytest.raises(GateBuildError) as build_exc:
        WORKTREE_GATES["tests"](declared_worktree, [], "main")
    assert build_exc.value.code == "CONFIG_ERROR"
    assert build_exc.value.hint


def test_setup_key_command_must_be_string_list(declared_worktree: Path) -> None:
    """Refs #10364 AC6 — setup.key_command must be a YAML string list."""
    _write_checks(
        declared_worktree,
        {
            "setup": {
                "command": ["true"],
                "key_command": "echo x",
            },
        },
    )
    with pytest.raises(TargetChecksError) as exc_info:
        load_target_checks(declared_worktree)
    assert exc_info.value.code == "CONFIG_ERROR"
    assert "setup.key_command" in str(exc_info.value)
    assert exc_info.value.hint is not None
    assert "list" in exc_info.value.hint.lower()


@pytest.mark.parametrize(
    "payload",
    [
        {"setup": {"extra": ["x"]}},
        {"setup": {"command": "not-a-list"}},
        {"setup": {"inputs": ["/absolute"]}},
        {"setup": {"path": ["../escape"]}},
    ],
)
def test_invalid_setup_declaration_raises_config_error(
    declared_worktree: Path,
    payload: dict,
) -> None:
    """Refs #8281 AC4 — invalid setup shapes raise CONFIG_ERROR."""
    _write_checks(declared_worktree, payload)
    with pytest.raises(TargetChecksError) as exc_info:
        load_target_checks(declared_worktree)
    assert exc_info.value.code == "CONFIG_ERROR"


@pytest.mark.parametrize(
    "payload",
    [
        {"version": {"policy": "auto"}},
        {"version": {"policy": "command", "bump_command": []}},
        {"version": {"policy": "none", "foo": 1}},
    ],
)
def test_invalid_version_declaration_raises(
    declared_worktree: Path,
    payload: dict,
) -> None:
    """Refs #8369 AC4 — invalid version shapes raise CONFIG_ERROR."""
    _write_checks(declared_worktree, payload)
    with pytest.raises(TargetChecksError) as exc_info:
        load_target_checks(declared_worktree)
    assert exc_info.value.code == "CONFIG_ERROR"


def test_declared_lint_sarif_builds_gate_with_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-6 — declared SARIF lint passes when only base-preexisting results."""
    origin = tmp_path / "origin"
    clone = tmp_path / "clone"
    origin.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "T")
    (origin / "README.md").write_text("init\n", encoding="utf-8")
    base_pkg = origin / "pkg"
    base_pkg.mkdir()
    (base_pkg / "mod.py").write_text("import json\n", encoding="utf-8")
    _git(origin, "add", "README.md", "pkg/mod.py")
    _git(origin, "commit", "-m", "base")
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "T")
    _git(clone, "remote", "set-url", "origin", str(origin))
    _git(clone, "fetch", "origin")
    bindir = tmp_path / "tools"
    bindir.mkdir()
    sarif = bindir / "sarif.sh"
    sarif.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            mkdir -p reports
            python3 - "$PWD" <<'PY'
            import json, sys
            from pathlib import Path
            root = Path(sys.argv[1])
            rel = "pkg/mod.py"
            uri = (root / rel).resolve().as_uri()
            doc = {
                "version": "2.1.0",
                "runs": [{
                    "results": [{
                        "ruleId": "R1",
                        "message": {"text": "json unused"},
                        "locations": [{
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": 1},
                            },
                        }],
                    }],
                }],
            }
            Path("reports/lint.sarif").write_text(json.dumps(doc), encoding="utf-8")
            PY
            exit 1
            """
        ),
        encoding="utf-8",
    )
    sarif.chmod(0o755)
    _load_config(tmp_path, monkeypatch, {"lint": {"command": ["/bin/sh", "-c", "exit 0"]}})
    _write_checks(
        clone,
        {
            "lint": {
                "command": [str(sarif)],
                "report": "sarif",
                "report_path": "reports/lint.sarif",
            },
        },
    )
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    assert isinstance(gate, CommandLintGate)
    assert gate.check("", []) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"lint": {"command": ["sh"], "report": "junit", "report_path": "x.sarif"}},
        {"lint": {"command": ["sh"], "report": "sarif"}},
        {"lint": {"command": ["sh"], "report_path": "reports/lint.sarif"}},
        {"lint": {"command": ["sh"], "report": "sarif", "report_path": "../lint.sarif"}},
    ],
)
def test_invalid_lint_report_declaration_raises(
    declared_worktree: Path,
    payload: dict,
) -> None:
    """Refs #8435 AC-7 — invalid lint report pairs raise CONFIG_ERROR."""
    _write_checks(declared_worktree, payload)
    with pytest.raises(TargetChecksError) as exc_info:
        load_target_checks(declared_worktree)
    assert exc_info.value.code == "CONFIG_ERROR"


def test_lint_gate_uses_origin_checks_when_worktree_differs(tmp_path: Path) -> None:
    """Refs #9037 — lint gate command comes from origin/main when worktree declaration differs."""
    origin = tmp_path / "origin"
    clone = _setup_repo(tmp_path)
    _commit_checks_on_origin(
        origin,
        clone,
        {"lint": {"command": ["sh", "-c", "exit 1"]}},
    )
    _write_checks(clone, {"lint": {"command": ["sh", "-c", "exit 0"]}})
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    assert isinstance(gate, CommandLintGate)
    assert gate._command == ("sh", "-c", "exit 1")


def test_tests_gate_uses_worktree_when_origin_has_no_declaration(tmp_path: Path) -> None:
    """Refs #9037 — tests gate uses worktree declaration when origin/main has none."""
    clone = _setup_repo(tmp_path)
    cmd = ["/bin/sh", "-c", "exit 0"]
    _write_checks(clone, {"test": {"command": cmd}})
    gate = WORKTREE_GATES["tests"](clone, [], "main")
    assert isinstance(gate, CommandTestsGate)
    assert gate._command == tuple(cmd)


def test_lint_gate_skips_when_no_declaration_anywhere(
    declared_worktree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #9037 — SkippedGate no_declaration when origin and worktree lack checks."""
    gate = WORKTREE_GATES["lint"](declared_worktree, [], "main")
    assert isinstance(gate, SkippedGate)
    gate.check("", [])
    assert "[lint] skipped (reason=no_declaration)" in capsys.readouterr().err


def test_tests_gate_build_fails_when_origin_ref_unreadable(
    declared_worktree: Path,
) -> None:
    """Refs #9037 — GateBuildError when origin base branch cannot be resolved."""
    _write_checks(declared_worktree, {"test": {"command": ["true"]}})
    with pytest.raises(GateBuildError):
        WORKTREE_GATES["tests"](declared_worktree, [], "no-such-remote-branch")
