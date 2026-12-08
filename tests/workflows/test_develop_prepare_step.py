"""Develop prepare step tests."""

from __future__ import annotations

from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import prepare as develop_prepare


def test_prepare_label_fetch_failure_returns_broken_andon(monkeypatch) -> None:
    """refs #7357: forge failures stop prepare as a broken andon."""
    def fail(_issue_number: str) -> list[str]:
        raise RuntimeError("forge unavailable")

    monkeypatch.setattr(develop_prepare, "_issue_labels", fail)
    ctx = StepContext(
        issue_number="7357",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
    )
    result = develop_prepare.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert result.andon.summary == "failed to fetch issue labels: forge unavailable"
