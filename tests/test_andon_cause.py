"""Andon cause classification for rule_ids that used to land in ``unknown`` (Refs #9452)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import issuesmith
from issuesmith.andon import Andon, answer_actions, classify_cause


def _andon(facts: dict) -> Andon:
    return Andon(
        id="wf:1:p1:0",
        kind="decision",
        issue=1,
        step="p1",
        summary="stopped",
        facts=facts,
    )


def _resume_may_answer(andon: Andon, step: str, *, prior_reruns: int) -> bool:
    actions = answer_actions(andon, prior_reruns=prior_reruns)
    resume = next(a for a in actions if a["action"] == f"resume_from_{step}")
    return resume["agent_may_answer"]


def test_repair_gave_up_is_issue_design_and_not_agent_resumable():
    """Refs #9452 AC-1."""
    andon = _andon(
        {"failed_step": "p1", "trigger": "step", "rule_ids": ["repair.gave_up"]}
    )
    assert classify_cause(andon) == "issue_design"
    assert _resume_may_answer(andon, "p1", prior_reruns=0) is False


def test_step_exit_nonzero_is_transient_and_agent_resumes_only_once():
    """Refs #9452 AC-2."""
    andon = _andon(
        {"failed_step": "p1", "trigger": "step_exit", "rule_ids": ["step.exit_nonzero"]}
    )
    assert classify_cause(andon) == "transient"
    assert _resume_may_answer(andon, "p1", prior_reruns=0) is True
    assert _resume_may_answer(andon, "p1", prior_reruns=1) is False


def test_non_repairable_issue_gate_violation_is_issue_design_without_table_entry():
    """Refs #9452 AC-3."""
    facts = {"trigger": "non_repairable", "rule_ids": ["consumer.check"]}
    assert classify_cause(_andon(facts)) == "unknown"
    assert (
        classify_cause(_andon({**facts, "issue_gate_rule_ids": ["consumer.check"]}))
        == "issue_design"
    )


def test_issue_gate_rule_ids_apply_only_to_non_repairable_trigger():
    """Refs #9452 AC-3 — other triggers do not use issue_gate_rule_ids."""
    andon = _andon(
        {
            "trigger": "repair_limit",
            "rule_ids": ["consumer.check"],
            "issue_gate_rule_ids": ["consumer.check"],
        }
    )
    assert classify_cause(andon) == "unknown"


def test_unlisted_rule_id_outside_issue_gate_stays_unknown():
    """Refs #9452 AC-4."""
    andon = _andon({"trigger": "step", "rule_ids": ["consumer.check"]})
    assert classify_cause(andon) == "unknown"


def _andon_calls_without_rule_id(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    missing: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.id if isinstance(func, ast.Name)
            else func.attr if isinstance(func, ast.Attribute)
            else None
        )
        if name != "Andon":
            continue
        if not any(kw.arg == "rule_id" for kw in node.keywords):
            missing.append(node.lineno)
    return missing


@pytest.mark.parametrize(
    "rule_id",
    ["design.declined", "design.verify_failed", "design.misconfigured"],
)
def test_design_failure_rule_ids_classify_cause_and_block_agent_resume(rule_id: str):
    """Refs #9643 AC-7 — design failure andons are not agent-resumable."""
    expected_cause = "line_defect" if rule_id == "design.misconfigured" else "issue_design"
    andon = _andon({"failed_step": "design", "trigger": "step", "rule_ids": [rule_id]})
    assert classify_cause(andon) == expected_cause
    assert _resume_may_answer(andon, "design", prior_reruns=0) is False


@pytest.mark.parametrize(
    ("rule_id", "expected"),
    [
        ("split.plan_invalid", "issue_design"),
        ("split.children_failed", "issue_design"),
        ("split.not_milestone", "issue_design"),
        ("split.validation_failed", "issue_design"),
        ("split.misconfigured", "line_defect"),
    ],
)
def test_split_step_rule_ids_classify_cause(rule_id: str, expected: str):
    """Refs #9451 AC-8 — split andon causes."""
    andon = _andon({"failed_step": "split", "trigger": "step", "rule_ids": [rule_id]})
    assert classify_cause(andon) == expected


def test_reference_line_and_dispatch_andons_carry_rule_id():
    """Refs #9452 AC-5."""
    pkg = Path(issuesmith.__file__).parent
    files = sorted((pkg / "lines" / "develop").glob("*.py")) + [pkg / "ops" / "dispatch.py"]
    missing = {
        str(path.relative_to(pkg)): lines
        for path in files
        if (lines := _andon_calls_without_rule_id(path))
    }
    assert missing == {}
