"""Develop implement step tests."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from issuesmith.config import StepConfig, get_config
from issuesmith.contract import StepContext


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )

def _init_feature_seed(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_feature.py").write_text(
        "from src import feature\n\n\ndef test_value():\n    assert feature.VALUE == 1\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "ref-host"\nversion = "0.0.0"\n\n'
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n\n"
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nextend-select = ["W291"]\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo / "jobs").mkdir()
    (repo / "logs").mkdir()

def _implement_ctx(worktree: Path, **overrides: str) -> StepContext:
    defaults = {
        "issue_number": "7401",
        "base_branch": "main",
        "handler_name": "develop",
        "is_cross_repo": "false",
        "target_clone_path": "",
        "source": "test",
        "workflow_name": "develop",
        "worktree_path": str(worktree),
        "branch": "feat/implement-ac",
        "target_repo": "example/reference-host",
        "allow_paths": "- src/**",
    }
    defaults.update(overrides)
    return StepContext(**defaults)

def _init_implement_repo(repo: Path, tmp_path: Path) -> None:
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "--bare", str(repo), str(origin)],
        check=True,
        capture_output=True,
    )
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "fetch", "origin")
    _git(repo, "checkout", "-b", "feat/implement-ac")

def _patch_implement_template_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmpl_dir: Path,
) -> None:
    from issuesmith.lines.develop import implement as develop_implement

    cfg = get_config()
    paths = replace(cfg.paths, template_dir=tmpl_dir)
    monkeypatch.setattr(
        develop_implement,
        "get_config",
        lambda: replace(cfg, paths=paths),
    )

def test_implement_pre_llm_gate_stops_before_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC1 — pre_llm gate blocks before run_order."""
    from issuesmith.engine import OrderRun
    from issuesmith.gate_registry import Violation
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    run_calls: list[str] = []
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: run_calls.append("called") or OrderRun(0, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "pre_llm_violations",
        lambda *_a, **_k: [
            Violation(
                rule_id="scope_breadth.too_large",
                severity="fail",
                message="scope too large",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )
        ],
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(
            issue_get=lambda *_a, **_k: {"body": "design body"}
        ),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", requires=("scope_breadth",), template="implement.md"),
    )
    assert run_calls == []
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.options == ["split", "reject"]

def test_implement_failure_status_line_is_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC2 — standalone failure marker is broken andon."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/feature.py")
    _git(repo, "commit", "-m", "impl")
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("do work\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: OrderRun(
            0, "PIPELINE_STATUS: IMPL_FAILED\n", ("IMPL_FAILED",)
        ),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "IMPL_FAILED" in result.andon.summary

def test_implement_nonzero_exit_with_commit_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC3 — nonzero exit with commits yields IMPL_DONE."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/feature.py")
    _git(repo, "commit", "-m", "impl")
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("do work\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: OrderRun(1, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert result.status == "done"
    assert result.markers == ["IMPL_DONE"]

def test_implement_order_receives_step_context_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC5 — template gets StepContext fields."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text(
        "base=${base_branch}\ntarget=${target_repo}\n",
        encoding="utf-8",
    )
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    captured: list[str] = []

    def _capture_order(_role, order, **_kwargs):
        captured.append(order)
        return OrderRun(1, "", ())

    monkeypatch.setattr(develop_implement, "run_order", _capture_order)
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    develop_implement.run(
        _implement_ctx(repo, base_branch="develop", target_repo="example/other"),
        StepConfig(module="", template="implement.md"),
    )
    assert captured
    assert "base=develop" in captured[0]
    assert "target=example/other" in captured[0]

def test_implement_order_receives_issue_body_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optional issue_body_file variable contains the body and is cleaned up."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text(
        "body=${issue_body_file}\n",
        encoding="utf-8",
    )
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    captured_path: list[Path] = []

    def _capture_order(_role, order, **_kwargs):
        path = Path(order.removeprefix("body=").strip())
        assert path.read_text(encoding="utf-8") == "design body"
        captured_path.append(path)
        return OrderRun(1, "", ())

    monkeypatch.setattr(develop_implement, "run_order", _capture_order)
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(
            issue_get=lambda *_a, **_k: {"body": "design body"}
        ),
    )
    develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert captured_path
    assert not captured_path[0].exists()

def test_implement_undefined_template_variable_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC6 — undefined template variable is broken andon."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("${no_such_var}\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    run_calls: list[str] = []
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: run_calls.append("called") or OrderRun(0, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert run_calls == []
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "no_such_var" in result.andon.summary
