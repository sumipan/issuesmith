"""tests/test_queue_config_driven.py -- config-driven queue labels and phase functions."""

from __future__ import annotations

import pytest
import yaml

from issuesmith.config import PhaseConfig, reset_config_cache
from tests.conftest import NEXUS_TEST_PHASES


@pytest.fixture(autouse=True)
def _clear_cache(tmp_path, monkeypatch):
    reset_config_cache()
    yield
    reset_config_cache()


def _write_cfg(tmp_path, monkeypatch, payload: dict) -> None:
    if "phases" not in payload:
        payload = {**payload, "phases": NEXUS_TEST_PHASES}
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


# ---------------------------------------------------------------------------
# PhaseConfig -- new fields
# ---------------------------------------------------------------------------


def test_phase_config_with_handler_and_preconditions():
    pc = PhaseConfig(
        name="develop", role="implementation", entry_step="x",
        handler="impl", preconditions=("draft-done",),
    )
    assert pc.handler == "impl"
    assert pc.preconditions == ("draft-done",)


# ---------------------------------------------------------------------------
# queue_triage label dicts -- config-driven
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _build_phases -- handler and preconditions parsed from YAML
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# handler_for_failed_step -- no hardcoded step names
# ---------------------------------------------------------------------------

def test_handler_for_failed_step_falls_back_to_impl(tmp_path, monkeypatch):
    _write_cfg(tmp_path, monkeypatch, {"repo": "test/repo"})
    import issuesmith.queue as qmod
    labels: set[str] = set()
    result = qmod.handler_for_failed_step("unknown-step", labels)
    assert result == "impl"


def test_handler_for_failed_step_uses_workflow_yaml(tmp_path, monkeypatch):
    """When workflow YAML is present, step-to-handler map is read from it."""
    wf_content = {
        "label_namespace": "issuesmith",
        "handlers": {
            "brushup": {"steps": [{"id": "design-entry", "template": "t.md"}]},
            "impl": {"steps": [{"id": "impl-entry", "template": "t.md"}]},
        },
    }
    wf_path = tmp_path / "issuesmith.yml"
    wf_path.write_text(yaml.safe_dump(wf_content), encoding="utf-8")
    cfg_content = {
        "repo": "test/repo",
        "paths": {"workflow": str(wf_path)},
    }
    _write_cfg(tmp_path, monkeypatch, cfg_content)
    import issuesmith.queue as qmod
    assert qmod.handler_for_failed_step("design-entry", set()) == "brushup"
    assert qmod.handler_for_failed_step("impl-entry", set()) == "impl"


def test_step_before_reads_workflow_depends(tmp_path, monkeypatch):
    """Refs #10321 AC-9."""
    wf_content = {
        "label_namespace": "issuesmith",
        "handlers": {
            "impl": {
                "steps": [
                    {"id": "p0"},
                    {"id": "p1", "depends": "p0"},
                    {"id": "p3", "depends": "p1"},
                    {"id": "cp2", "depends": ["p1", "p3"]},
                    {"id": "m1", "depends": ["cp2", "p3"]},
                ],
            },
        },
    }
    wf_path = tmp_path / "workflow.yml"
    wf_path.write_text(yaml.safe_dump(wf_content), encoding="utf-8")
    _write_cfg(tmp_path, monkeypatch, {"repo": "test/repo", "paths": {"workflow": str(wf_path)}})
    import issuesmith.queue as qmod

    assert qmod.step_before("m1") == "cp2"
    assert qmod.step_before("cp2") == "p3"
    assert qmod.step_before("p0") is None
    assert qmod.step_before("missing-step") is None


# ---------------------------------------------------------------------------
# phase_preconditions -- declaration-driven
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ops/labels._MANAGED_PHASES -- config-driven
# ---------------------------------------------------------------------------

