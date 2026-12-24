from __future__ import annotations

import logging
import textwrap
from types import SimpleNamespace as NS

import pytest
import yaml

from issuesmith.contract import StepResult

_FAKE_STEP = textwrap.dedent(
    """\
    from issuesmith.contract import StepResult

    _last_allow_paths: str = ""
    _last_target_repo: str = ""

    def run(ctx):
        global _last_allow_paths, _last_target_repo
        _last_allow_paths = ctx.allow_paths
        _last_target_repo = ctx.target_repo
        return StepResult(status="done", markers=["TEST_DONE"])
    """
)


@pytest.fixture
def dispatch_scope_env(tmp_path, monkeypatch, pytestconfig):
    from issuesmith.config import reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    data = yaml.safe_load(bundled.read_text())
    queue_dir = tmp_path / "queue"
    metrics = tmp_path / "metrics.jsonl"
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
        "metrics": str(metrics),
        "worktrees_dir": str(tmp_path / "worktrees"),
    }
    fake_pkg = tmp_path / "fake_step"
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_text("")
    (fake_pkg / "runner.py").write_text(_FAKE_STEP, encoding="utf-8")
    mod = "fake_step.runner"
    data["steps"] = {
        **data.get("steps", {}),
        "prepare": {"module": mod, "requires": []},
        "verify": {"module": mod, "requires": []},
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.delenv("ISSUESMITH_QUEUE_DIR", raising=False)
    monkeypatch.delenv("METRICS_JSONL_PATH", raising=False)
    monkeypatch.delenv("AGENT_SKILLS_DIR", raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()

    import issuesmith.ops.dispatch as dispatch

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(dispatch, "_STEP_MODULES", {"prepare": mod, "verify": mod})
    return dispatch, mod


def _issue_body(*, allow_paths: list[str], target_repo: str = "example/reference-host") -> str:
    paths_lines = "\n".join(f"  - {p}" for p in allow_paths)
    return (
        f"```yaml\n"
        f"target_repo: {target_repo}\n"
        f"base_branch: main\n"
        f"allow_paths:\n"
        f"{paths_lines}\n"
        f"```\n\n"
        f"## Design\n"
        f"x\n"
    )


def _dispatch_argv(step: str, *, allow_paths: str, target_repo: str = "example/reference-host") -> list[str]:
    return [
        step,
        "issue_number=7",
        f"allow_paths={allow_paths}",
        f"target_repo={target_repo}",
        "base_branch=main",
        "worktree_path=/tmp/wt",
        "pipeline_id=issue-7-abc",
    ]


def _read_captured(mod_name: str) -> tuple[str, str]:
    import importlib

    mod = importlib.import_module(mod_name)
    return mod._last_allow_paths, mod._last_target_repo


@pytest.mark.parametrize("step", ["verify", "prepare"])
def test_dispatch_refreshes_allow_paths_from_issue_body(
    dispatch_scope_env, monkeypatch, step
):
    dispatch, mod = dispatch_scope_env
    body = _issue_body(allow_paths=["src/a.py", "tests/test_new.py"])
    monkeypatch.setattr(
        dispatch,
        "get_forge",
        lambda: NS(issue_get=lambda *_a, **_k: {"body": body}),
    )

    frozen = "- src/a.py"
    rc = dispatch.main(_dispatch_argv(step, allow_paths=frozen))
    assert rc == 0
    captured, _ = _read_captured(mod)
    assert "tests/test_new.py" in captured
    assert "- src/a.py" in captured


def test_dispatch_keeps_frozen_allow_paths_when_forge_fails(
    dispatch_scope_env, monkeypatch, caplog
):
    dispatch, mod = dispatch_scope_env

    def _boom(*_a, **_k):
        raise RuntimeError("forge down")

    monkeypatch.setattr(dispatch, "get_forge", lambda: NS(issue_get=_boom))
    frozen = "- src/a.py"
    with caplog.at_level(logging.WARNING, logger="issuesmith.ops.dispatch"):
        rc = dispatch.main(_dispatch_argv("verify", allow_paths=frozen))
    assert rc == 0
    captured, _ = _read_captured(mod)
    assert captured == frozen
    warnings = [
        r
        for r in caplog.records
        if r.name == "issuesmith.ops.dispatch"
        and r.levelno == logging.WARNING
        and "#7" in r.message
        and "allow_paths" in r.message
    ]
    assert len(warnings) == 1


def test_dispatch_keeps_frozen_target_repo_when_body_differs(
    dispatch_scope_env, monkeypatch, caplog
):
    dispatch, mod = dispatch_scope_env
    body = _issue_body(allow_paths=["src/a.py"], target_repo="other/supported")
    monkeypatch.setattr(
        dispatch,
        "get_forge",
        lambda: NS(issue_get=lambda *_a, **_k: {"body": body}),
    )
    frozen_repo = "example/reference-host"
    with caplog.at_level(logging.WARNING, logger="issuesmith.ops.dispatch"):
        rc = dispatch.main(
            _dispatch_argv("verify", allow_paths="- src/a.py", target_repo=frozen_repo)
        )
    assert rc == 0
    _, captured_repo = _read_captured(mod)
    assert captured_repo == frozen_repo
    warnings = [
        r
        for r in caplog.records
        if r.name == "issuesmith.ops.dispatch"
        and "target_repo" in r.message
        and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1