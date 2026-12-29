"""``issuesmith.ops.rehearse.rehearse_check_steps`` scenarios.

Each ``check_of`` step is rehearsed with a passing and a failing scenario on a
temporary forge and worktree the rehearsal creates itself. Configs are written
from scratch under ``tmp_path``; the review template lives in a ``template_dir``
there and the review reply is the rehearsal's own scripted reply.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from ghdag.config import load_project_config

from issuesmith import env as env_vars
from issuesmith.config import ConfigError, get_config, reset_config_cache
from issuesmith.ops import rehearse as rehearse_module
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
    monkeypatch.delenv("GHDAG_FORGE", raising=False)
    monkeypatch.delenv("GHDAG_FORGE_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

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


def test_review_without_ac_complete_is_rehearsed_and_matches(write_config):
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
    assert [r.actual for r in results] == ["passed", "rejected"]
    assert all(r.matched for r in results)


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


def _two_configs(write_config, tmp_path, monkeypatch):
    """Return (path_a, path_b); env points at A, A has no check_of step, B has one."""
    path_a = write_config({})
    a = tmp_path / "a.yaml"
    a.write_text(path_a.read_text(encoding="utf-8"), encoding="utf-8")
    path_b = write_config({"chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]}})
    b = tmp_path / "b.yaml"
    b.write_text(path_b.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv(env_vars.CONFIG, str(a))
    reset_config_cache()
    return a, b


def test_steps_come_from_config_path_not_ambient_env(write_config, tmp_path, monkeypatch):
    a, b = _two_configs(write_config, tmp_path, monkeypatch)
    results = rehearse_check_steps(b)
    assert [(r.step_id, r.scenario) for r in results] == [("chk", "pass"), ("chk", "fail")]
    assert rehearse_check_steps(a) == ()


def test_config_cache_restored_after_success(write_config, tmp_path, monkeypatch):
    a, b = _two_configs(write_config, tmp_path, monkeypatch)
    cfg_a = get_config()
    assert "chk" not in cfg_a.steps
    assert rehearse_check_steps(b)
    assert get_config() is cfg_a


def test_config_cache_restored_after_raise(write_config, tmp_path, monkeypatch):
    a, b = _two_configs(write_config, tmp_path, monkeypatch)
    cfg_a = get_config()

    def boom(*args, **kwargs):
        raise KeyError("boom")

    monkeypatch.setattr(rehearse_module, "_init_repo", boom)
    with pytest.raises(KeyError):
        rehearse_check_steps(b)
    assert get_config() is cfg_a


_CHECK_ONLY = {"chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]}}
_REVIEW_STEP = {
    "chk": {
        "module": "x.y",
        "check_of": "work",
        "requires": ["review"],
        "accepts": ["ac_complete"],
        "review": _REVIEW,
    }
}


def _forbid_github(monkeypatch):
    from ghdag.forge import GitHubClient

    def boom(*args, **kwargs):
        raise AssertionError("GitHubClient must not be used")

    monkeypatch.setattr(GitHubClient, "__init__", boom)


@pytest.mark.parametrize("steps", [_CHECK_ONLY, _REVIEW_STEP])
def test_rehearsal_selects_local_forge_without_variables(write_config, monkeypatch, steps):
    _forbid_github(monkeypatch)
    path = write_config(steps)
    results = rehearse_check_steps(path)
    assert len(results) == 2
    assert all(r.matched for r in results), [r.detail for r in results]


def test_relative_config_path_resolves_and_cwd_is_restored(write_config, tmp_path, monkeypatch):
    write_config(_CHECK_ONLY)
    monkeypatch.delenv(env_vars.CONFIG, raising=False)
    monkeypatch.chdir(tmp_path)
    results = rehearse_check_steps(Path("issuesmith.yaml"))
    assert all(r.matched for r in results)
    assert Path.cwd() == tmp_path


def test_project_config_untouched_and_relative_paths_resolve_to_project(
    write_config, tmp_path, monkeypatch
):
    path = write_config(_CHECK_ONLY)
    ghdag_dir = tmp_path / ".ghdag"
    ghdag_dir.mkdir()
    cfg_file = ghdag_dir / "config.yml"
    cfg_file.write_text("forge: github\naudit_path: audit/log.jsonl\n", encoding="utf-8")
    before = cfg_file.read_bytes()
    seen = []
    real = rehearse_module.run_check

    def spy(*args, **kwargs):
        seen.append(load_project_config().audit_path)
        return real(*args, **kwargs)

    monkeypatch.setattr(rehearse_module, "run_check", spy)
    results = rehearse_check_steps(path)
    assert all(r.matched for r in results)
    assert cfg_file.read_bytes() == before
    assert seen
    assert all(Path(p) == tmp_path / "audit" / "log.jsonl" for p in seen)


def test_overriding_environment_stops_rehearsal(write_config, monkeypatch):
    from ghdag.forge import GitHubClient

    calls: list[str] = []
    monkeypatch.setattr(GitHubClient, "__init__", lambda self, *a, **k: None)
    for name in ("create_issue", "get_issue", "list_issues", "add_comment", "comment"):
        if hasattr(GitHubClient, name):
            monkeypatch.setattr(
                GitHubClient, name, lambda *a, _n=name, **k: calls.append(_n)
            )
    path = write_config(_CHECK_ONLY)
    monkeypatch.setenv("GHDAG_FORGE", "github")
    results = rehearse_check_steps(path)
    assert results
    for r in results:
        assert r.actual == "error"
        assert "could not select the temporary local forge" in r.detail
    assert calls == []
