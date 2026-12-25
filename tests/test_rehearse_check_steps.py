"""``issuesmith.ops.rehearse.rehearse_check_steps`` scenarios.

Each ``check_of`` step is rehearsed with a passing and a failing scenario on a
temporary forge and worktree the rehearsal creates itself. Configs are written
from scratch under ``tmp_path``; the review template lives in a ``template_dir``
there and the review reply is the rehearsal's own scripted reply.
"""

from __future__ import annotations

import pytest
import yaml

from issuesmith import env as env_vars
from issuesmith.config import ConfigError, reset_config_cache
from issuesmith.ops.rehearse import rehearse_check_steps

_REVIEW = {
    "role": "review",
    "template": "review.md",
    "success_status": "REVIEW_PASS",
    "failure_status": "REVIEW_FAILED",
}


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    for name in (
        env_vars.REDO_ATTEMPT,
        env_vars.REDO_REASON_PATH,
        env_vars.REDO_PREVIOUS_RESULT,
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    reset_config_cache()


@pytest.fixture
def write_config(tmp_path, monkeypatch):
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "review.md").write_text("Review issue $issue_number\n", encoding="utf-8")
    monkeypatch.setenv(env_vars.FORGE, "local")
    monkeypatch.setenv(env_vars.FORGE_ROOT, str(tmp_path / "unused-forge"))

    def _write(steps: dict):
        data = {
            "repo": "o/a",
            "supported_repos": ["o/a"],
            "phases": [
                {"name": "p", "role": "implementation", "entry_step": "work", "handler": "develop"}
            ],
            "paths": {"template_dir": str(templates)},
            "engines": {"review": {"heavy": [["claude", "claude-opus-5-5"]]}},
            "steps": {"work": {"module": "x.y"}, **steps},
        }
        path = tmp_path / "issuesmith.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        monkeypatch.setenv(env_vars.CONFIG, str(path))
        reset_config_cache()
        return path

    return _write


def _by_scenario(results):
    return {r.scenario: r for r in results}


def test_no_check_of_step_returns_empty_tuple(write_config):
    path = write_config({})
    assert rehearse_check_steps(path) == ()


def test_check_only_step_passes_and_rejects(write_config):
    path = write_config(
        {"chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]}}
    )
    results = rehearse_check_steps(path)
    assert len(results) == 2
    scenarios = _by_scenario(results)
    assert scenarios["pass"].expected == "passed"
    assert scenarios["pass"].actual == "passed"
    assert scenarios["fail"].expected == "rejected"
    assert scenarios["fail"].actual == "rejected"
    for r in results:
        assert r.step_id == "chk"
        assert r.matched
        assert r.detail == "no accepts"
        assert r.skipped_gates == ("pr_scope",)


def test_review_step_passes_and_rejects(write_config):
    path = write_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["review"],
                "accepts": ["ac_complete"],
                "review": _REVIEW,
            }
        }
    )
    results = rehearse_check_steps(path)
    scenarios = _by_scenario(results)
    assert set(scenarios) == {"pass", "fail"}
    assert scenarios["pass"].actual == "passed"
    assert scenarios["fail"].actual == "rejected"
    for r in results:
        assert r.matched, r.detail
        assert r.skipped_gates == ()


def test_each_check_of_step_is_rehearsed(write_config):
    path = write_config(
        {
            "a_chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]},
            "b_chk": {"module": "x.y", "check_of": "work", "requires": ["scope"]},
        }
    )
    results = rehearse_check_steps(path)
    assert [(r.step_id, r.scenario) for r in results] == [
        ("a_chk", "pass"),
        ("a_chk", "fail"),
        ("b_chk", "pass"),
        ("b_chk", "fail"),
    ]
    assert all(r.matched for r in results)
    assert results[2].skipped_gates == ("scope",)


def test_review_without_ac_complete_is_unsupported(write_config):
    path = write_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["review"],
                "review": _REVIEW,
            }
        }
    )
    results = rehearse_check_steps(path)
    assert [r.scenario for r in results] == ["pass", "fail"]
    for r in results:
        assert r.actual == "unsupported"
        assert not r.matched
        assert r.detail == "check_of step requires gate review and accepts ac_complete"
    assert (results[0].expected, results[1].expected) == ("passed", "rejected")


def test_check_only_step_with_accepts_is_unsupported(write_config):
    path = write_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["pr_scope"],
                "accepts": ["ac_complete"],
            }
        }
    )
    results = rehearse_check_steps(path)
    assert len(results) == 2
    for r in results:
        assert r.actual == "unsupported"
        assert not r.matched
        assert r.detail == "check-only step with accepts is not rehearsed"
        assert r.skipped_gates == ("pr_scope",)


def test_review_gate_without_review_config_is_rejected_by_config(write_config):
    # A step that requires ``review`` without a ``review`` section cannot be loaded,
    # so the "review is not configured" branch of the rehearsal is unreachable here.
    path = write_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["review"],
                "accepts": ["ac_complete"],
            }
        }
    )
    with pytest.raises(ConfigError) as info:
        rehearse_check_steps(path)
    assert "review" in info.value.message
