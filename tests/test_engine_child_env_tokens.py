"""GitHub variables seen by the LLM call, per role.

Only the LLM call is faked; the guarded engine entry runs as it does in production.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
import yaml
from ghdag.llm import LLMResult

from issuesmith import engine
from issuesmith.config import reset_config_cache

_OK = "STEP_DONE"
_FAILED = "STEP_FAILED"
_TOKENS = {"GITHUB_TOKEN": "made-up-github-token", "GH_TOKEN": "made-up-gh-token"}


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "state" / "q.jsonl"),
        "queue_state": str(tmp_path / "state" / "s.json"),
        "queue_lock": str(tmp_path / "state" / "q.lock"),
        "metrics": str(tmp_path / "state" / "metrics.jsonl"),
        "quota_state": str(tmp_path / "state" / "quota.json"),
        "engine_state": str(tmp_path / "state" / "engine.yaml"),
        "worktrees_dir": str(tmp_path / "worktrees"),
    }
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for name in ("GHDAG_TASK_UUID", "ISSUESMITH_TIMEOUT_SEC", "ISSUESMITH_CALLER_STEP",
                 "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in _TOKENS.items():
        monkeypatch.setenv(name, value)
    reset_config_cache()
    return tmp_path


def _run_role(env: Path, monkeypatch, role: str) -> dict[str, str]:
    seen: dict[str, str] = {}
    sink = io.StringIO()
    engine.emit_pipeline_reply(_OK, sink=sink)
    reply = sink.getvalue()

    def fake_call(prompt, **_kwargs):
        seen.update(os.environ)
        return LLMResult(
            body=reply, stdout=reply, stderr="", returncode=0,
            engine_used="claude", model_used="m",
        )

    monkeypatch.setattr(engine, "call", fake_call)
    tpl = env / f"{role}.md"
    tpl.write_text("do the work for issue $issue_number\n")
    engine.run_guarded_result(
        role, str(tpl), ["issue_number=1"], [_OK], _FAILED,
        cwd=str(env), require_setup=False,
    )
    return seen


@pytest.mark.parametrize(("role", "expect_tokens"), [("review", False), ("design", True)])
def test_llm_child_environment_per_role(env, monkeypatch, role, expect_tokens):
    seen = _run_role(env, monkeypatch, role)

    assert seen, "the fake call was not reached"
    for name, value in _TOKENS.items():
        if expect_tokens:
            assert seen.get(name) == value
        else:
            assert name not in seen
        assert os.environ[name] == value
