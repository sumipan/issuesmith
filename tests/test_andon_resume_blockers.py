"""Andon resume answers respect upstream step blockers."""
from __future__ import annotations

import pytest

from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT

ISSUE = 42
ANDON_ID = f"issuesmith:{ISSUE}:review:0"


@pytest.fixture(autouse=True)
def bundled_config(tmp_config, monkeypatch):
    from issuesmith.config import reset_config_cache

    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
    reset_config_cache()
    yield
    reset_config_cache()


def _step(step_name: str, status: str = "failed", *, uuid: str | None = None, depends: list[str] | None = None):
    from ghdag.status import StepStatus

    return StepStatus(
        uuid=uuid or f"uuid-{step_name}",
        step_name=step_name,
        depends=depends or [],
        status=status,
        started_at=None,
        elapsed_sec=None,
        result_path=None,
        done_value=None,
        failure_class=None,
        cause=None,
        retry_policy=None,
        blocked_by=None,
    )


def _review_andon(**kwargs):
    from issuesmith.andon import AndonRecord

    defaults = dict(
        id=ANDON_ID,
        kind="blocked",
        issue=ISSUE,
        step="review",
        summary="review failed",
        facts={"failed_step": "review"},
    )
    defaults.update(kwargs)
    return AndonRecord(**defaults)


def _implement_blocker():
    return [_step("implement", "failed")]


class _OpenAndonClient:
    repo = "o/r"

    def graphql(self, query, variables=None):
        return {"viewer": {"login": "bot"}}

    def __init__(self, andon, *, comments: list[dict] | None = None):
        from issuesmith.andon import to_comment

        self.andon = andon
        self.comments = comments or [
            {"author": "bot", "body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}
        ]
        self.issue_comments: list[tuple[int, str]] = []
        self.project_calls: list[int] = []

    def list_issues(self, label=None, state=None):
        if label and label.startswith("issuesmith:andon-"):
            return [{"number": self.andon.issue}]
        return []

    def get_issue_comments(self, number):
        return self.comments

    def issue_comment(self, number, body):
        self.issue_comments.append((number, body))


def test_answer_actions_swaps_blocked_resume_for_root_step(monkeypatch):
    from issuesmith.andon import answer_actions

    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda issue, from_step: _implement_blocker() if from_step == "review" else [],
    )
    actions = answer_actions(_review_andon())
    action_names = [a["action"] for a in actions]
    assert "resume_from_review" not in action_names
    implement = next(a for a in actions if a["action"] == "resume_from_implement")
    assert implement["source"] == "default"


def test_answer_actions_drops_dep_failed_only_without_duplicating(monkeypatch):
    from issuesmith.andon import AndonRecord, answer_actions

    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda *_a, **_k: [_step("implement", "dep_failed"), _step("lint", "dep_failed")],
    )
    andon = _review_andon()
    actions = answer_actions(andon)
    assert not any(a.get("op") == "resume" and a.get("from_step") == "review" for a in actions)

    andon_with_implement = AndonRecord(
        id=ANDON_ID,
        kind="blocked",
        issue=ISSUE,
        step="review",
        summary="review failed",
        options=["resume_from_implement"],
        facts={"failed_step": "review"},
    )
    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda *_a, **_k: [_step("implement", "failed")],
    )
    actions2 = answer_actions(andon_with_implement)
    assert sum(1 for a in actions2 if a["action"] == "resume_from_implement") == 1


def test_answer_actions_unchanged_when_blockers_empty_or_unavailable(monkeypatch):
    from issuesmith.andon import answer_actions

    monkeypatch.setattr("issuesmith.andon.resume_blockers", lambda *_a, **_k: [])
    baseline = answer_actions(_review_andon())

    monkeypatch.setattr("issuesmith.andon.resume_blockers", lambda *_a, **_k: None)
    assert answer_actions(_review_andon()) == baseline

    monkeypatch.setattr("issuesmith.andon.resume_blockers", lambda *_a, **_k: [])
    assert answer_actions(_review_andon()) == baseline


def test_answer_refuses_blocked_resume(monkeypatch, tmp_path):
    from issuesmith.andon import ResumeBlockedError, answer

    client = _OpenAndonClient(_review_andon())
    metrics = tmp_path / "metrics.jsonl"
    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda *_a, **_k: _implement_blocker(),
    )
    monkeypatch.setattr(
        "issuesmith.andon.project_issue",
        lambda *a, **k: client.project_calls.append(a[1]) or ([], []),
    )

    with pytest.raises(ResumeBlockedError) as excinfo:
        answer(client, ANDON_ID, "resume_from_review", metrics_path=metrics)
    msg = str(excinfo.value)
    assert f"resume {ISSUE} --from implement" in msg
    assert "--mark-done implement" in msg
    assert client.issue_comments == []
    assert client.project_calls == []
    assert not metrics.exists()


def test_answer_proceeds_when_blockers_empty(monkeypatch, tmp_path):
    from issuesmith.andon import answer

    client = _OpenAndonClient(_review_andon())
    metrics = tmp_path / "metrics.jsonl"
    resume_calls: list[tuple] = []

    monkeypatch.setattr("issuesmith.andon.resume_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(
        "issuesmith.andon.project_issue",
        lambda *a, **k: ([], []),
    )

    def _resume(issue, **kwargs):
        resume_calls.append((issue, kwargs))
        return 0

    monkeypatch.setattr("issuesmith.andon.resume", _resume)
    answer(client, ANDON_ID, "resume_from_review", metrics_path=metrics)
    assert len(client.issue_comments) == 1
    text = metrics.read_text(encoding="utf-8")
    assert "andon_answered" in text
    assert resume_calls == [(ISSUE, {"from_step": "review", "force": True})]


def test_resume_blockers_reads_statuses(monkeypatch):
    from issuesmith.resume import _upstream_blockers, resume_blockers

    implement = _step("implement", "failed", uuid="u-impl")
    review = _step("review", "failed", uuid="u-rev", depends=["u-impl"])
    steps = [implement, review]
    monkeypatch.setattr("issuesmith.resume._generation_keys_available", lambda: True)
    monkeypatch.setattr("issuesmith.resume._read_step_statuses", lambda *a, **k: steps)
    result = resume_blockers(ISSUE, "review")
    assert result == _upstream_blockers(steps, "review")


def test_resume_blockers_oserror_is_silent(monkeypatch, capsys):
    from issuesmith.resume import resume_blockers

    monkeypatch.setattr("issuesmith.resume._generation_keys_available", lambda: True)

    def _boom(*_a, **_k):
        raise OSError("nope")

    monkeypatch.setattr("issuesmith.resume._read_step_statuses", _boom)
    assert resume_blockers(ISSUE, "review") is None
    assert capsys.readouterr().err == ""


def test_cli_andon_answer_reports_resume_blocked(monkeypatch, capsys):
    from issuesmith.andon import ResumeBlockedError

    msg = (
        f"cannot resume #{ISSUE} from 'review': upstream step(s) not succeeded: implement (failed)\n"
        f"  option 1 (re-run the failed step):   python3 -m issuesmith resume {ISSUE} --from implement\n"
        f"  option 2 (its output already exists): python3 -m issuesmith resume {ISSUE} --from review --mark-done implement"
    )

    def _answer(*_a, **_k):
        raise ResumeBlockedError(msg)

    monkeypatch.setattr("issuesmith.andon.answer", _answer)
    monkeypatch.setattr("ghdag.forge.get_forge", lambda **_k: object())

    with pytest.raises(SystemExit) as exc:
        main(["andon", "answer", ANDON_ID, "resume_from_review", "--by", "human"])
    assert exc.value.code == ERROR_EXIT["FAILED"]
    err = capsys.readouterr().err
    assert f"resume {ISSUE} --from implement" in err
    assert "--mark-done implement" in err
    assert "answer with one of the options above" in err


def test_apply_auto_answers_escalates_blocked_entry(monkeypatch, capsys):
    from issuesmith.andon import (
        AndonRecord,
        AutoAnswerPlan,
        ResumeBlockedError,
        apply_auto_answers,
        to_comment,
    )

    blocked_id = f"issuesmith:{ISSUE}:review:0"
    ok_id = f"issuesmith:{ISSUE + 1}:prepare:0"
    blocked = _review_andon(id=blocked_id)
    ok = AndonRecord(
        id=ok_id,
        kind="decision",
        issue=ISSUE + 1,
        step="prepare",
        summary="gate",
    )

    class _Client:
        repo = "o/r"

        def graphql(self, query, variables=None):
            return {"viewer": {"login": "bot"}}

        def __init__(self):
            self.by_issue = {
                ISSUE: blocked,
                ISSUE + 1: ok,
            }
            self.issue_comments: list[tuple[int, str]] = []

        def list_issues(self, label=None, state=None):
            if label and label.startswith("issuesmith:andon-"):
                return [{"number": n} for n in self.by_issue]
            return []

        def get_issue_comments(self, number):
            andon = self.by_issue[number]
            return [{"author": "bot", "body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}]

        def issue_comment(self, number, body):
            self.issue_comments.append((number, body))

    client = _Client()
    answered: list[str] = []

    def _answer(cli, andon_id, action, **kwargs):
        if action == "resume_from_review":
            raise ResumeBlockedError("blocked")
        answered.append(andon_id)
        return None

    monkeypatch.setattr("issuesmith.andon.answer", _answer)
    monkeypatch.setattr("issuesmith.andon.project_issue", lambda *a, **k: ([], []))

    plan = AutoAnswerPlan(
        answers=[
            {
                "andon_id": blocked_id,
                "issue": ISSUE,
                "rule": "rerun",
                "action": "resume_from_review",
            },
            {
                "andon_id": ok_id,
                "issue": ISSUE + 1,
                "rule": "reject_gate",
                "action": "reject",
            },
        ]
    )
    apply_auto_answers(client, plan)
    assert answered == [ok_id]
    assert len(plan.escalations) == 1
    esc = plan.escalations[0]
    assert esc["kind"] == "resume_blocked"
    assert esc["andon_id"] == blocked_id
    assert esc["rule"] == "rerun"

_WIDEN_BODY = "```yaml\ntarget_repo: o/r\nallow_paths:\n  - a.py\n```\n"


class _WidenClient(_OpenAndonClient):
    def __init__(self, andon):
        super().__init__(andon)
        self.body = _WIDEN_BODY
        self.updates: list[str] = []

    def issue_get(self, number, fields=None):
        return {"body": self.body}

    def issue_update(self, number, **kwargs):
        self.updates.append(kwargs["body"])
        self.body = kwargs["body"]


def _widen_andon():
    return _review_andon(options=["widen:b.py", "reject"])


def _patch_widen(monkeypatch, blockers_by_step, resume_calls):
    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda issue, from_step: blockers_by_step.get(from_step),
    )
    monkeypatch.setattr("issuesmith.andon.project_issue", lambda *a, **k: ([], []))

    def _resume(issue, **kwargs):
        resume_calls.append((issue, kwargs))
        return 0

    monkeypatch.setattr("issuesmith.andon.resume", _resume)


def test_widen_redirects_to_root_failed_step(monkeypatch, tmp_path):
    from issuesmith.andon import answer, widen_resume_step

    client = _WidenClient(_widen_andon())
    calls: list[tuple] = []
    _patch_widen(monkeypatch, {"review": _implement_blocker(), "implement": []}, calls)
    assert widen_resume_step(_widen_andon()) == "implement"
    assert answer(client, ANDON_ID, "widen:b.py", metrics_path=tmp_path / "m.jsonl") is None
    assert calls == [(ISSUE, {"from_step": "implement", "force": True})]
    assert "b.py" in client.body
    assert len(client.issue_comments) == 1


@pytest.mark.parametrize("blockers", [[], None])
def test_widen_without_blockers_resumes_without_force(monkeypatch, tmp_path, blockers):
    from issuesmith.andon import answer

    client = _WidenClient(_widen_andon())
    calls: list[tuple] = []
    _patch_widen(monkeypatch, {"review": blockers}, calls)
    answer(client, ANDON_ID, "widen:b.py", metrics_path=tmp_path / "m.jsonl")
    assert calls == [(ISSUE, {"from_step": "review"})]


@pytest.mark.parametrize(
    "blockers_by_step",
    [
        {"review": [_step("implement", "dep_failed")]},
        {"review": _implement_blocker(), "implement": [_step("prepare", "failed")]},
    ],
)
def test_widen_refused_when_root_cannot_be_resumed(monkeypatch, tmp_path, blockers_by_step):
    from issuesmith.andon import ResumeBlockedError, answer, answer_actions

    client = _WidenClient(_widen_andon())
    calls: list[tuple] = []
    _patch_widen(monkeypatch, blockers_by_step, calls)
    assert not [a for a in answer_actions(_widen_andon()) if a.get("op") == "widen"]
    with pytest.raises(ResumeBlockedError):
        answer(client, ANDON_ID, "widen:b.py", metrics_path=tmp_path / "m.jsonl")
    assert client.body == _WIDEN_BODY
    assert client.updates == []
    assert client.issue_comments == []
    assert calls == []


def test_widen_listed_when_redirect_possible(monkeypatch):
    from issuesmith.andon import answer_actions

    _patch_widen(monkeypatch, {"review": _implement_blocker(), "implement": []}, [])
    actions = answer_actions(_widen_andon())
    assert any(a["action"] == "widen:b.py" for a in actions)


def test_second_answer_reports_already_answered_once_the_label_is_gone(monkeypatch):
    import issuesmith.andon as andon_mod
    from issuesmith.andon import AndonNotFoundError, answer

    class _LabelFollowingClient(_OpenAndonClient):
        labelled = True

        def list_issues(self, label=None, state=None):
            return super().list_issues(label, state) if self.labelled else []

        def issue_comment(self, number, body):
            super().issue_comment(number, body)
            self.comments.append({"author": "bot", "body": body, "created_at": "2026-01-02T00:00:00Z"})

    client = _LabelFollowingClient(_review_andon())

    def _drop_label(*_a, **_k):
        client.labelled = False
        return [], []

    monkeypatch.setattr(andon_mod, "project_issue", _drop_label)
    monkeypatch.setattr(andon_mod, "resume", lambda *_a, **_k: 0)
    monkeypatch.setattr(andon_mod, "resume_blockers", lambda *_a, **_k: [])

    answer(client, ANDON_ID, "resume")
    with pytest.raises(AndonNotFoundError) as info:
        answer(client, ANDON_ID, "resume_from_implement")
    assert "already answered" in str(info.value)
    assert "resume" in str(info.value)
    assert len(client.issue_comments) == 1
