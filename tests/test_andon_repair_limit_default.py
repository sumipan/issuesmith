"""A repair_limit andon recommends resuming from the step that writes code."""
from __future__ import annotations

import pytest
import yaml



@pytest.fixture(autouse=True)
def bundled_config(pytestconfig, monkeypatch):
    from issuesmith.config import reset_config_cache

    monkeypatch.setenv(
        "ISSUESMITH_CONFIG",
        str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"),
    )
    reset_config_cache()
    from issuesmith import andon as andon_mod

    monkeypatch.setattr(andon_mod, "resume_blockers", lambda issue, step: [])
    yield
    reset_config_cache()


def answer_actions(*a, **k):
    from issuesmith.andon import answer_actions as f

    return f(*a, **k)


def to_comment(*a, **k):
    from issuesmith.andon import to_comment as f

    return f(*a, **k)


def from_comment(*a, **k):
    from issuesmith.andon import from_comment as f

    return f(*a, **k)


def _andon(step: str, trigger: str | None = "repair_limit"):
    from issuesmith.andon import AndonRecord

    facts = {"failed_step": step}
    if trigger:
        facts["trigger"] = trigger
    return AndonRecord(
        id=f"issuesmith:7:{step}:0",
        kind="decision",
        issue=7,
        step=step,
        summary="s",
        facts=facts,
    )


def _defaults(actions):
    return [a["action"] for a in actions if a.get("source") == "default" and a.get("op") == "resume"]


def test_review_repair_limit_defaults_to_implement():
    actions = answer_actions(_andon("review"))
    assert _defaults(actions)[0] == "resume_from_implement"
    review = [a for a in actions if a.get("action") == "resume_from_review"]
    assert review and review[0]["source"] == "repeated"


def test_verify_repair_limit_defaults_to_implement():
    assert _defaults(answer_actions(_andon("verify")))[0] == "resume_from_implement"


@pytest.mark.parametrize("trigger", ["non_repairable", None])
def test_other_trigger_keeps_failed_step(trigger):
    assert _defaults(answer_actions(_andon("review", trigger)))[0] == "resume_from_review"


def test_prepare_repair_limit_keeps_failed_step():
    assert _defaults(answer_actions(_andon("prepare")))[0] == "resume_from_prepare"


def test_blocker_swap_still_applies(monkeypatch):
    from ghdag.status import StepStatus

    def blockers(issue, step):
        if step != "implement":
            return []
        return [
            StepStatus(
                uuid="u", step_name="prepare", depends=[], status="failed",
                started_at=None, elapsed_sec=None, result_path=None,
                done_value=None, failure_class=None, cause=None,
            )
        ]

    from issuesmith import andon as andon_mod

    monkeypatch.setattr(andon_mod, "resume_blockers", blockers)
    assert _defaults(answer_actions(_andon("review")))[0] == "resume_from_prepare"


def test_to_comment_actions():
    body = to_comment(_andon("review"))
    start = body.index("```andon")
    inner = body[body.index("\n", start) + 1 : body.index("```", start + 3)]
    data = yaml.safe_load(inner)
    defaults = [a["action"] for a in data["actions"] if a["source"] == "default" and a["op"] == "resume"]
    assert defaults[0] == "resume_from_implement"
    assert from_comment(body) is not None
