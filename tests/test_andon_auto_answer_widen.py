"""Auto-answer rule action ``widen_repair_candidates``."""
from __future__ import annotations

import json
import logging

import pytest
import yaml

from issuesmith import andon as andon_mod
from issuesmith.andon import (
    AndonRecord,
    apply_auto_answers,
    from_comment,
    plan_auto_answers,
    to_comment,
)
from issuesmith.config import ConfigError, get_config, reset_config_cache

ISSUE = 7
ANDON_ID = f"issuesmith:{ISSUE}:repair:0"
BODY = "```yaml\ntarget_repo: o/r\nallow_paths:\n  - src/a.py\n```\n\nbody\n"


def _write_config(tmp_path, pytestconfig, rule_extra=None, monkeypatch=None):
    base = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    data = yaml.safe_load(base.read_text(encoding="utf-8"))
    rule = {
        "name": "widen",
        "match": {"rule_id": "repair.gave_up"},
        "action": "widen_repair_candidates",
    }
    rule.update(rule_extra or {})
    data["andon"] = {"auto_answer": [rule]}
    data.setdefault("paths", {})["metrics"] = str(tmp_path / "metrics.jsonl")
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return cfg_path


@pytest.fixture
def load(tmp_path, pytestconfig, monkeypatch):
    def _load(rule_extra=None):
        path = _write_config(tmp_path, pytestconfig, rule_extra)
        monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
        monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
        reset_config_cache()
        return get_config()

    yield _load
    reset_config_cache()


def _andon(candidates, **kw):
    facts = {"failed_step": "implement"}
    if candidates is not None:
        facts["repair_widen_candidates"] = candidates
    return AndonRecord(
        id=ANDON_ID,
        kind="decision",
        issue=ISSUE,
        step="repair",
        rule_id="repair.gave_up",
        summary="gave up",
        facts=facts,
        **kw,
    )


class _Client:
    repo = "o/r"

    def graphql(self, query, variables=None):
        return {"viewer": {"login": "bot"}}

    def __init__(self, andon, notes=()):
        self.comments = [{"author": "bot", "body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}]
        self.comments.extend({"author": "bot", "body": n, "created_at": "2026-01-02T00:00:00Z"} for n in notes)
        self.posted: list[tuple[int, str]] = []
        self.body = BODY
        self.updates: list[str] = []

    def list_issues(self, label=None, state=None):
        if label and label.startswith("issuesmith:andon-"):
            return [{"number": ISSUE}]
        return []

    def get_issue_comments(self, number):
        return self.comments

    def issue_comment(self, number, body):
        self.posted.append((number, body))

    def issue_get(self, number, fields=None):
        return {"body": self.body}

    def issue_update(self, number, body=None, **kw):
        if body is not None:
            self.body = body
            self.updates.append(body)


def _rule(cfg):
    return cfg.andon.auto_answer


def test_plans_concrete_widen_and_resumes_failed_step(load, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py", "tests/test_b.py"]))
    blockers_calls: list[tuple] = []
    resume_calls: list[tuple] = []
    monkeypatch.setattr(
        andon_mod, "resume_blockers", lambda *a, **k: blockers_calls.append(a) or []
    )
    monkeypatch.setattr(andon_mod, "project_issue", lambda *a, **k: ([], []))
    monkeypatch.setattr(
        andon_mod, "resume", lambda issue, **k: resume_calls.append((issue, k)) or 0
    )
    plan = plan_auto_answers(client, _rule(cfg))
    assert len(plan.answers) == 1
    assert plan.answers[0]["action"] == "widen:tests/test_a.py,tests/test_b.py"
    assert plan.escalations == []

    apply_auto_answers(client, plan)
    assert "tests/test_a.py" in client.body and "tests/test_b.py" in client.body
    allow = yaml.safe_load(client.body.split("```yaml\n")[1].split("\n```")[0])["allow_paths"]
    assert {"src/a.py", "tests/test_a.py", "tests/test_b.py"} <= set(allow)
    assert resume_calls == [(ISSUE, {"from_step": "implement"})]
    assert blockers_calls and blockers_calls[0][1] == "implement"


def test_existing_note_is_exhausted(load):
    cfg = load()
    note = andon_mod._note_comment(ANDON_ID, "auto_answer", "widen")
    client = _Client(_andon(["tests/test_a.py"]), notes=[note])
    plan = plan_auto_answers(client, _rule(cfg))
    assert plan.answers == []
    assert [e["kind"] for e in plan.escalations] == ["auto_answer_exhausted"]


@pytest.mark.parametrize(
    ("candidates", "reason"),
    [
        ([], "empty"),
        ([f"tests/t{i}.py" for i in range(6)], "too_many"),
        (["docs/x.MD"], "document"),
        (["tests/*.py"], "wildcard"),
        (["tests/"], "directory"),
        (None, "missing"),
        (["/abs/x.py"], "absolute"),
        (["a/../b.py"], "parent"),
        (["a,b.py"], "comma"),
    ],
)
def test_refusals(load, candidates, reason):
    cfg = load()
    client = _Client(_andon(candidates))
    plan = plan_auto_answers(client, _rule(cfg))
    assert plan.answers == []
    assert len(plan.escalations) == 1
    esc = plan.escalations[0]
    assert esc["kind"] == "auto_answer_refused"
    assert esc["reason"].startswith(reason)
    assert client.posted == []


def test_max_files_raises_limit(load):
    cfg = load({"max_files": 6})
    client = _Client(_andon([f"tests/t{i}.py" for i in range(6)]))
    plan = plan_auto_answers(client, _rule(cfg))
    assert len(plan.answers) == 1


def test_fixed_action_unchanged(load):
    cfg = load({"action": "reject"})
    client = _Client(_andon([]))
    plan = plan_auto_answers(client, _rule(cfg))
    assert plan.answers[0]["action"] == "reject"


def test_answered_by_rule_in_metrics(load, tmp_path, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    monkeypatch.setattr(andon_mod, "resume_blockers", lambda *a, **k: [])
    monkeypatch.setattr(andon_mod, "project_issue", lambda *a, **k: ([], []))
    monkeypatch.setattr(andon_mod, "resume", lambda *a, **k: 0)
    apply_auto_answers(client, plan_auto_answers(client, _rule(cfg)))
    rows = [
        json.loads(line)
        for line in (tmp_path / "metrics.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    answered = [r for r in rows if r.get("event") == "andon_answered"]
    assert len(answered) == 1
    assert answered[0]["answered_by"] == "rule:widen"
    assert answered[0]["action"] == "widen:tests/test_a.py"


def test_config_default_and_invalid(load):
    assert load().andon.auto_answer[0].max_files == 5
    with pytest.raises(ConfigError):
        load({"max_files": 0})


def test_resume_target_uses_failed_step(load):
    load()
    rec = _andon(["x.py"])
    assert andon_mod._resume_target(ANDON_ID, "widen:x.py", rec) == (ISSUE, "implement")
    assert andon_mod._resume_target(ANDON_ID, "widen:x.py") == (ISSUE, "repair")
    assert andon_mod._resume_target(ANDON_ID, "resume", rec) == (ISSUE, "repair")
    other = f"issuesmith:{ISSUE}:review:0"
    assert andon_mod._resume_target(other, "widen:x.py", rec) == (ISSUE, "review")


def test_facts_roundtrip(load):
    load()
    rec = from_comment(to_comment(_andon(["a.py", "b/"])))
    assert rec.facts["repair_widen_candidates"] == ["a.py", "b/"]


IMPL_ID = f"issuesmith:{ISSUE}:implement:0"


def _impl_andon(candidates, allowed="unset", step="implement"):
    facts = {"repair_widen_candidates": candidates}
    if allowed != "unset":
        facts["widen_allowed_paths"] = allowed
    return AndonRecord(
        id=IMPL_ID,
        kind="decision",
        issue=ISSUE,
        step=step,
        rule_id="implement.no_commit",
        summary="no commit",
        facts=facts,
    )


def _plan(load, andon):
    cfg = load({"match": {"rule_id": "implement.no_commit"}})
    client = _Client(andon)
    return client, plan_auto_answers(client, _rule(cfg))


def test_implement_answers_same_package(load):
    _, plan = _plan(load, _impl_andon(["src/pkg/b.py"], ["src/pkg/a.py"]))
    assert [a["action"] for a in plan.answers] == ["widen:src/pkg/b.py"]


def test_implement_refuses_outside_package_as_whole(load):
    _, plan = _plan(load, _impl_andon(["tests/test_a.py", "src/other/c.py"], ["src/pkg/a.py"]))
    assert plan.answers == []
    assert "outside_package: src/other/c.py" in json.dumps(plan.escalations)


def test_implement_refuses_missing_allowed_paths(load):
    _, plan = _plan(load, _impl_andon(["tests/test_a.py"]))
    assert plan.answers == []
    assert "missing: widen_allowed_paths" in json.dumps(plan.escalations)


def test_renamed_step_refuses_outside_package(load):
    andon = _impl_andon(["tests/test_a.py", "src/other/c.py"], ["src/pkg/a.py"], step="p1")
    _, plan = _plan(load, andon)
    assert plan.answers == []
    assert "outside_package: src/other/c.py" in json.dumps(plan.escalations)


def test_renamed_step_answers_same_package(load):
    _, plan = _plan(load, _impl_andon(["src/pkg/b.py"], ["src/pkg/a.py"], step="p1"))
    assert [a["action"] for a in plan.answers] == ["widen:src/pkg/b.py"]


def test_renamed_step_refuses_missing_allowed_paths(load):
    _, plan = _plan(load, _impl_andon(["tests/test_a.py"], step="p1"))
    assert plan.answers == []
    assert "missing: widen_allowed_paths" in json.dumps(plan.escalations)


def test_implement_widen_resumes_implement(load):
    load()
    assert andon_mod._widen_resume_step("implement", _impl_andon(["x.py"], [])) == "implement"


def test_bundled_example_rule_widens_tests_and_resumes_implement(
    tmp_path, pytestconfig, monkeypatch
):
    base = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    text = base.read_text(encoding="utf-8")
    marker = "# andon:\n"
    tail = text[text.rindex(marker) :]
    block = "\n".join(
        ln[2:] if ln.startswith("# ") else ln[1:] for ln in tail.splitlines()
    )
    data = yaml.safe_load(text)
    data.update(yaml.safe_load(block))
    data.setdefault("paths", {})["metrics"] = str(tmp_path / "metrics.jsonl")
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
    reset_config_cache()
    try:
        cfg = get_config()
        client = _Client(_impl_andon(["tests/test_a.py", "tests/test_b.py"], ["src/a.py"]))
        resume_calls: list[tuple] = []
        monkeypatch.setattr(andon_mod, "resume_blockers", lambda *a, **k: [])
        monkeypatch.setattr(andon_mod, "project_issue", lambda *a, **k: ([], []))
        monkeypatch.setattr(
            andon_mod, "resume", lambda issue, **k: resume_calls.append((issue, k)) or 0
        )
        plan = plan_auto_answers(client, _rule(cfg))
        assert [a["action"] for a in plan.answers] == ["widen:tests/test_a.py,tests/test_b.py"]
        apply_auto_answers(client, plan)
        assert "tests/test_a.py" in client.body
        assert resume_calls == [(ISSUE, {"from_step": "implement"})]
    finally:
        reset_config_cache()


def test_rule_matches_oscillation_by_rule_id(load):
    cfg = load({"match": {"rule_id": "repair.oscillation"}, "action": "reject"})
    osc = AndonRecord(
        id=ANDON_ID,
        kind="decision",
        issue=ISSUE,
        step="repair",
        rule_id="repair.oscillation",
        summary="oscillation",
        options=["reject"],
        facts={"trigger": "repair_oscillation", "rule_ids": ["lint.x"], "failed_step": "implement"},
    )
    client = _Client(osc)
    plan = plan_auto_answers(client, _rule(cfg))
    assert [(a["andon_id"], a["action"]) for a in plan.answers] == [(ANDON_ID, "reject")]
    assert plan.escalations == []
    assert andon_mod._andon_matches_rule(osc, _rule(cfg)[0])
    assert not andon_mod._andon_matches_rule(_andon(["a.py"]), _rule(cfg)[0])


def test_refused_auto_answer_is_left_out_and_next_is_processed(load, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    plan = plan_auto_answers(client, _rule(cfg))
    second = dict(plan.answers[0], andon_id="issuesmith:7:repair:1")
    plan.answers.append(second)
    calls: list[str] = []

    def _answer(c, andon_id, action, **kw):
        calls.append(andon_id)
        if andon_id == ANDON_ID:
            raise andon_mod.AndonNotFoundError(andon_id, answered_action="resume")
        return None

    monkeypatch.setattr(andon_mod, "answer", _answer)
    result = apply_auto_answers(client, plan)
    assert calls == [ANDON_ID, "issuesmith:7:repair:1"]
    assert [e["andon_id"] for e in result.answers] == ["issuesmith:7:repair:1"]
    assert result.escalations == []


def test_design_refused_auto_answer_escalates_and_is_dropped(load, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    plan = plan_auto_answers(client, _rule(cfg))

    def _answer(*a, **k):
        raise andon_mod.ResumeBlockedError("design changed", hint="answer design_changed")

    monkeypatch.setattr(andon_mod, "answer", _answer)
    result = apply_auto_answers(client, plan)
    assert result.answers == []
    assert [e["kind"] for e in result.escalations] == ["resume_blocked"]


def test_failed_resume_is_escalated_logged_and_commented(load, monkeypatch, caplog):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    plan = plan_auto_answers(client, _rule(cfg))
    monkeypatch.setattr(andon_mod, "answer", lambda *a, **k: "resume of step implement failed")
    with caplog.at_level("ERROR"):
        result = apply_auto_answers(client, plan)
    assert result.answers == []
    assert result.escalations == [
        {
            "kind": "resume_failed",
            "issue": ISSUE,
            "andon_id": ANDON_ID,
            "rule": result.escalations[0]["rule"],
            "summary": "resume of step implement failed",
        }
    ]
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert any("resume of step implement failed" in body for _n, body in client.posted)


def test_failed_resume_comment_error_does_not_stop_next_entry(load, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    plan = plan_auto_answers(client, _rule(cfg))
    plan.answers.append(dict(plan.answers[0], andon_id="issuesmith:7:repair:1"))
    results = iter(["boom", None])
    monkeypatch.setattr(andon_mod, "answer", lambda *a, **k: next(results))
    orig = client.issue_comment

    def _comment(number, body):
        if "resume failed" in body:
            raise RuntimeError("no network")
        orig(number, body)

    client.issue_comment = _comment
    result = apply_auto_answers(client, plan)
    assert [e["andon_id"] for e in result.answers] == ["issuesmith:7:repair:1"]
    assert [e["kind"] for e in result.escalations] == ["resume_failed"]


def test_successful_resume_stays_in_answers(load, monkeypatch):
    cfg = load()
    client = _Client(_andon(["tests/test_a.py"]))
    plan = plan_auto_answers(client, _rule(cfg))
    monkeypatch.setattr(andon_mod, "answer", lambda *a, **k: None)
    result = apply_auto_answers(client, plan)
    assert len(result.answers) == 1
    assert result.escalations == []
