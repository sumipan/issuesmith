"""Develop line design step (refs #9454)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from issuesmith.config import StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.engine import VerifiedFailure
from issuesmith.lines.develop import design as develop_design


def _write_design_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    steps: dict | None = None,
) -> Path:
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "design.md").write_text("order\n", encoding="utf-8")
    (templates / "design-recover.md").write_text("recover\n", encoding="utf-8")
    default_steps = {
        "design": {
            "template": "design.md",
            "recover_template": "design-recover.md",
            "tier": {"kind": "design_doc"},
            "verify": "design_doc",
        },
    }
    data = {
        "repo": "example/repo",
        "paths": {"template_dir": str(templates)},
        "steps": steps if steps is not None else default_steps,
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.chdir(tmp_path)
    reset_config_cache()
    return cfg_path


def _design_ctx(*, issue_number: str = "42", execution_constraints: str = "batch") -> StepContext:
    return StepContext(
        issue_number=issue_number,
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="test",
        workflow_name="issuesmith",
        worktree_path=str(Path.cwd()),
        execution_constraints=execution_constraints,
    )


def _design_step() -> StepConfig:
    return get_config().steps["design"]


def test_design_step_returns_done_when_verifier_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9454 — verifier exit 0 yields done and passes design verify contract."""
    _write_design_config(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    def fake_verifier(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return 0

    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": "## Design\nx\n"}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)

    result = develop_design.run(_design_ctx(), _design_step(), verifier=fake_verifier)
    assert result.status == "done"
    assert result.markers == []
    args = captured["args"]
    kwargs = captured["kwargs"]
    assert args[0] == "design"
    assert args[5] == "python3 -m issuesmith verify design 42"
    assert str(args[6]).endswith("design-recover.md")
    assert kwargs["emit_status"] == develop_design.DESIGN_DONE
    assert kwargs["max_loops"] == 2


@pytest.mark.parametrize(
    ("body", "expected_tier"),
    [
        ("## Design\nbody\n", "heavy"),
        ("plain issue body\n", "light"),
    ],
)
def test_design_step_passes_tier_from_issue_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    expected_tier: str,
) -> None:
    """Refs #9454 — design_doc tier follows issue body headings."""
    _write_design_config(tmp_path, monkeypatch)
    captured: dict[str, str] = {}

    def fake_verifier(*_a, **kwargs):
        captured["tier"] = kwargs["tier"]
        return 0

    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": body}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)

    develop_design.run(_design_ctx(), _design_step(), verifier=fake_verifier)
    assert captured["tier"] == expected_tier


@pytest.mark.parametrize(
    ("detail", "expect_in_summary"),
    [
        ("x" * 1001, "x" * 1000),
        ("", "stopped without returning a reason"),
    ],
    ids=["truncates_reason", "no_reason_summary"],
)
def test_design_step_declined_andon_includes_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    detail: str,
    expect_in_summary: str,
) -> None:
    """Refs #9643 AC-4 — declined decision andon summarizes LLM reason."""
    _write_design_config(tmp_path, monkeypatch)
    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": ""}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)

    def fake_verifier(*_args, **kwargs):
        on_failure = kwargs.get("on_failure")
        if on_failure is not None:
            on_failure(VerifiedFailure("declined", detail))
        return 1

    result = develop_design.run(
        _design_ctx(),
        _design_step(),
        verifier=fake_verifier,
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "design.declined"
    assert expect_in_summary in result.andon.summary
    assert result.andon.options == ["resume_from_design", "reject"]


def test_design_step_verify_failed_andon_includes_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9643 AC-5 — verify_failed blocked andon cites gate rule ids."""
    _write_design_config(tmp_path, monkeypatch)
    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": ""}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)
    report = "rule_id: design_lint\nmessage: invalid heading\n"

    def fake_verifier(*_args, **kwargs):
        on_failure = kwargs.get("on_failure")
        if on_failure is not None:
            on_failure(VerifiedFailure("verify_failed", report))
        return 1

    result = develop_design.run(
        _design_ctx(),
        _design_step(),
        verifier=fake_verifier,
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "design.verify_failed"
    assert "design_lint" in result.andon.summary
    assert result.andon.options == ["resume_from_design"]


def test_design_step_process_failed_andon_uses_engine_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9643 AC-6 — process failure yields engine.process_failed blocked andon."""
    _write_design_config(tmp_path, monkeypatch)
    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": ""}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)

    def fake_verifier(*_args, **kwargs):
        on_failure = kwargs.get("on_failure")
        if on_failure is not None:
            on_failure(VerifiedFailure("process_failed", "role process exited with code 9"))
        return 1

    result = develop_design.run(
        _design_ctx(),
        _design_step(),
        verifier=fake_verifier,
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "engine.process_failed"
    assert "code 9" in result.andon.summary
    assert result.andon.options == ["resume_from_design"]


def test_design_step_without_recover_template_skips_recovery_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9454 — missing recover_template sets max_loops 0 and empty recover path."""
    _write_design_config(
        tmp_path,
        monkeypatch,
        steps={
            "design": {
                "template": "design.md",
                "tier": {"kind": "design_doc"},
                "verify": "design_doc",
            },
        },
    )
    captured: dict[str, object] = {}

    def fake_verifier(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return 0

    fake_forge = MagicMock()
    fake_forge.issue_get.return_value = {"body": ""}
    monkeypatch.setattr(develop_design, "get_forge", lambda **_k: fake_forge)

    develop_design.run(_design_ctx(), _design_step(), verifier=fake_verifier)
    assert captured["kwargs"]["max_loops"] == 0
    assert captured["args"][6] == ""


@pytest.mark.parametrize(
    "step",
    [
        StepConfig(template="design.md"),
        StepConfig(template="design.md", verify="design_doc"),
    ],
    ids=["missing_verify", "foreign_step_object"],
)
def test_design_step_broken_without_valid_step_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: StepConfig,
) -> None:
    """Refs #9454 — invalid step binding does not invoke verifier."""
    if step.verify == "design_doc":
        _write_design_config(tmp_path, monkeypatch)
        step = replace(get_config().steps["design"])
    else:
        _write_design_config(tmp_path, monkeypatch)
    called = {"n": 0}

    def fake_verifier(*_a, **_k):
        called["n"] += 1
        return 0

    result = develop_design.run(_design_ctx(), step, verifier=fake_verifier)
    assert called["n"] == 0
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
