"""Auto-answer rule action ``widen_repair_candidates``."""
from __future__ import annotations

import json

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
    def __init__(self, andon, notes=()):
        self.comments = [{"body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}]
        self.comments.extend({"body": n, "created_at": "2026-01-02T00:00:00Z"} for n in notes)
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
