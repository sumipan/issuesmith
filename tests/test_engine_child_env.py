"""Refs sumipan/issuesmith#7402 — child env: ISSUESMITH_CONFIG and worktree PATH."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from ghdag.llm import LLMResult
from ghdag.quota import EngineQuotaState, QuotaSnapshot

from issuesmith.config import load_config, reset_config_cache
from issuesmith.engine import RoleSelection, _execute


def _available():
    return EngineQuotaState(
        status="available",
        observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        resume_at=None,
        reason=None,
    )


@pytest.fixture()
def exe_mocks(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda role, tier=None: RoleSelection(engine="claude", model="m"),
    )
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda role: 600.0)
    qg = MagicMock()
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: qg)
    qg.snapshot.return_value = QuotaSnapshot(
        engines={"claude": _available(), "codex": _available()},
        draining_engines={},
        running_tasks={},
        limits={},
    )


def test_child_inherits_host_config_not_worktree_local(
    exe_mocks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Refs #7402 AC7 — ISSUESMITH_CONFIG points at the host config."""
    host_root = tmp_path / "host"
    host_root.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    host_cfg = host_root / "issuesmith.yaml"
    host_cfg.write_text(yaml.safe_dump({"repo": "org/r"}), encoding="utf-8")
    (worktree / "issuesmith.yaml").write_text(
        yaml.safe_dump({"repo": "wt/r"}), encoding="utf-8"
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(host_cfg))
    reset_config_cache()
    captured: list[str] = []

    def _record(*_a, **_k):
        captured.append(os.environ.get("ISSUESMITH_CONFIG", ""))
        assert load_config().root.resolve() == host_root.resolve()
        return LLMResult(
            stdout="",
            stderr="",
            body="",
            usage=None,
            returncode=0,
            failure_class=None,
            engine_used="claude",
            model_used="m",
            attempts=1,
            quota_reported=False,
            additional_tags={},
        )

    monkeypatch.setattr("issuesmith.engine.call", MagicMock(side_effect=_record))
    _execute("implementation", "p", cwd=str(worktree))
    assert captured
    assert Path(captured[0]).resolve() == host_cfg.resolve()
    reset_config_cache()
    os.environ.pop("ISSUESMITH_CONFIG", None)


def test_engine_child_drops_host_virtual_env_until_call_returns(
    exe_mocks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Refs #8719 AC7 — _execute hides issuesmith VIRTUAL_ENV in child and restores after."""
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    seen: list[str | None] = []

    def _record(*_a, **_k):
        seen.append(os.environ.get("VIRTUAL_ENV"))
        return LLMResult(
            stdout="",
            stderr="",
            body="",
            usage=None,
            returncode=0,
            failure_class=None,
            engine_used="claude",
            model_used="m",
            attempts=1,
            quota_reported=False,
            additional_tags={},
        )

    monkeypatch.setattr("issuesmith.engine.call", MagicMock(side_effect=_record))
    _execute("implementation", "p", cwd=str(worktree))
    assert seen == [None]
    assert os.environ.get("VIRTUAL_ENV") == sys.prefix


def test_child_path_unchanged_without_declaration(
    exe_mocks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Refs #8372 AC6 — child PATH matches parent when target has no declaration."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    prior = os.environ.get("PATH", "")
    captured: list[str] = []

    def _record(*_a, **_k):
        captured.append(os.environ.get("PATH", ""))
        return LLMResult(
            stdout="",
            stderr="",
            body="",
            usage=None,
            returncode=0,
            failure_class=None,
            engine_used="claude",
            model_used="m",
            attempts=1,
            quota_reported=False,
            additional_tags={},
        )

    monkeypatch.setattr("issuesmith.engine.call", MagicMock(side_effect=_record))
    _execute("implementation", "p", cwd=str(worktree))
    assert captured[0] == prior


def test_run_guarded_output_extra_env_visible_during_execute_and_restored(
    exe_mocks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Refs #8402 AC7 — extra_env applies only for _execute and is restored."""
    monkeypatch.delenv("ISSUESMITH_READ_ONLY", raising=False)
    monkeypatch.setattr(
        "issuesmith.engine._maybe_raise_guarded_transient", lambda *_a, **_k: None
    )
    seen: list[str | None] = []
    ok_stdout = "```ghdag\nstatus: ok\ncode: DIAG_OK\n```\n"

    def _fake_execute(_role, _content, **_kwargs):
        seen.append(os.environ.get("ISSUESMITH_READ_ONLY"))
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = ok_stdout
        proc.stderr = ""
        proc.engine_used = "claude"
        proc.failure_class = None
        return proc

    monkeypatch.setattr("issuesmith.engine._execute", _fake_execute)
    template = tmp_path / "order.md"
    template.write_text("ok", encoding="utf-8")
    from issuesmith.engine import run_guarded_output

    rc, _stdout = run_guarded_output(
        "design",
        str(template),
        [],
        ["DIAG_OK"],
        "DIAG_FAIL",
        extra_env={"ISSUESMITH_READ_ONLY": "1"},
    )
    assert rc == 0
    assert seen == ["1"]
    assert "ISSUESMITH_READ_ONLY" not in os.environ
