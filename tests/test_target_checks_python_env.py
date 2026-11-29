"""Python venv resolution when the target worktree declares checks (refs #8229)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.command import run_command
from issuesmith.target_checks import CHECKS_RELPATH
from issuesmith.worktree_python import python_bin_for


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_declared_worktree_skips_python_bin_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8229 — checks.yaml present: do not invoke tests.python_bin_command."""
    host = tmp_path / "host"
    host.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_checks(worktree, {"test": {"command": ["true"]}})
    script = host / "must-not-run"
    script.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    script.chmod(0o755)
    calls: list[list[str]] = []

    def _run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("issuesmith.worktree_python.subprocess.run", _run)
    cfg = host / "issuesmith.yaml"
    cfg.write_text(
        yaml.safe_dump({"repo": "r", "tests": {"python_bin_command": [str(script)]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    assert python_bin_for(worktree) is None
    assert calls == []
    reset_config_cache()


def test_undeclared_worktree_calls_python_bin_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8229 — no checks.yaml: resolve bin via tests.python_bin_command."""
    host = tmp_path / "host"
    host.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (venv_bin / "python").chmod(0o755)
    script = host / "resolver"
    script.write_text(
        "#!/bin/sh\nlast=\"$1\"; shift; while [ $# -gt 0 ]; do last=\"$1\"; shift; done; "
        "printf '%s\\n' \"$last\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, str(venv_bin) + "\n", "")

    monkeypatch.setattr("issuesmith.worktree_python.subprocess.run", _run)
    cfg = host / "issuesmith.yaml"
    cfg.write_text(
        yaml.safe_dump({"repo": "r", "tests": {"python_bin_command": [str(script)]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    assert python_bin_for(worktree) == venv_bin.resolve()
    reset_config_cache()


def test_run_command_path_has_no_venv_bin_when_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8229 — declared worktree: run_command does not prefix PATH with venv bin."""
    host = tmp_path / "host"
    host.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_checks(worktree, {"test": {"command": ["true"]}})
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (venv_bin / "python").chmod(0o755)
    script = host / "resolver"
    script.write_text(f"#!/bin/sh\necho {venv_bin}\n", encoding="utf-8")
    script.chmod(0o755)
    cfg = host / "issuesmith.yaml"
    cfg.write_text(
        yaml.safe_dump({"repo": "r", "tests": {"python_bin_command": [str(script)]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    rc, path_out = run_command(worktree, ["sh", "-c", 'printf %s "$PATH"'])
    assert rc == 0
    first = path_out.split(":")[0]
    assert first != str(venv_bin.resolve())
    reset_config_cache()
