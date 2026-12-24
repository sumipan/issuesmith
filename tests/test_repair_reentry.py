from __future__ import annotations

import os

import pytest

from issuesmith import env
from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import repair


@pytest.fixture(autouse=True)
def _config(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    from issuesmith.config import reset_config_cache

    for name in list(os.environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv(env.CONFIG, str(bundled))
    reset_config_cache()
    yield
    reset_config_cache()


class _Stop(Exception):
    pass


def _ctx(tmp_path, violations: str = "- X: broken") -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(tmp_path),
        source="t",
        workflow_name="w",
        repair_violations=violations,
        repair_step_origin="verify",
    )


def _step() -> StepConfig:
    return StepConfig(template="repair.md")


def test_reentry_returns_andon_when_active(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv(env.REPAIR_ACTIVE, "1")

    def boom(*a, **k):
        raise AssertionError("must not run")

    monkeypatch.setattr(repair, "run_guarded_output", boom)
    result = repair.run(_ctx(tmp_path), _step())
    assert result.status == "andon"
    assert result.andon.rule_id == "step.repair_reentered"


@pytest.mark.parametrize("prior", [None, ""])
def test_variable_set_during_run_and_restored(monkeypatch: pytest.MonkeyPatch, tmp_path, prior):
    if prior is None:
        monkeypatch.delenv(env.REPAIR_ACTIVE, raising=False)
    else:
        monkeypatch.setenv(env.REPAIR_ACTIVE, prior)
    seen: list[str | None] = []

    def fake(*a, **k):
        seen.append(os.environ.get(env.REPAIR_ACTIVE))
        raise _Stop

    monkeypatch.setattr(repair, "run_guarded_output", fake)
    with pytest.raises(_Stop):
        repair.run(_ctx(tmp_path), _step())
    assert seen == ["1"]
    assert os.environ.get(env.REPAIR_ACTIVE) == prior
