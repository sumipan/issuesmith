"""The ``design_changed`` andon action rebuilds a worktree whose recorded design no longer matches."""
from types import SimpleNamespace

import pytest

from test_resume_design_changed import BRANCH, ISSUE, _ref_exists, line  # noqa: F401


@pytest.fixture(autouse=True)
def _bundled_config(monkeypatch, pytestconfig):
    from issuesmith.config import reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(bundled))
    reset_config_cache()
    yield
    reset_config_cache()


def _andon():
    from issuesmith.andon import AndonRecord

    return AndonRecord(
        id=f"issuesmith:{ISSUE}:implement:0",
        kind="broken",
        issue=ISSUE,
        step="implement",
        summary="implement failed",
        facts={"failed_step": "implement"},
    )


@pytest.mark.parametrize("state", ["mismatch", "invalid"])
def test_changed_design_offers_only_design_changed(state):
    from issuesmith.andon import answer_actions

    actions = answer_actions(_andon(), design_state=state)
    assert len(actions) == 1
    assert actions[0]["action"] == "design_changed"
    assert actions[0]["op"] == "rebuild"
    assert actions[0]["agent_may_answer"] is False


@pytest.mark.parametrize("state", ["match", "missing", None])
def test_unchanged_design_keeps_the_usual_actions(state):
    from issuesmith.andon import answer_actions

    assert answer_actions(_andon(), design_state=state) == answer_actions(_andon())


def test_design_changed_counts_as_a_resume():
    from issuesmith.andon import _action_is_resume

    assert _action_is_resume("design_changed")


def test_answering_design_changed_rebuilds_the_worktree(line):  # noqa: F811
    from issuesmith.andon import _call_resume_hook

    line.forge.body = line.forge.body.replace("- change b", "- change c")
    assert _call_resume_hook(line.forge, _andon().id, "design_changed", _andon()) is None
    assert not line.worktree.exists()
    assert not _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert len(line.recovers) == 1


def test_failed_rebuild_returns_one_line_reason(line):  # noqa: F811
    from issuesmith.andon import _call_resume_hook

    line.cfg.paths.exec_jsonl.unlink()
    reason = _call_resume_hook(line.forge, _andon().id, "design_changed", _andon())
    assert reason is not None and "\n" not in reason
    assert "rebuild" in reason
    assert line.worktree.is_dir()


def test_listed_records_use_the_design_state_of_the_listed_body(line):  # noqa: F811
    from issuesmith.andon import list_open_records, to_comment

    comments = [{"author": "bot", "body": to_comment(_andon()), "created_at": "2026-01-01T00:00:00Z"}]

    class _Client:
        repo = "o/r"

        def graphql(self, query, variables=None):
            return {"viewer": {"login": "bot"}}

        def list_issues(self, label=None, state=None):
            return [{"number": ISSUE, "body": line.forge.body}]

        def get_issue_comments(self, number):
            return comments

    def _actions():
        return [[a["action"] for a in rec["actions"]] for rec in list_open_records(_Client())]

    before = _actions()
    assert len(before) == 1 and "design_changed" not in before[0]
    line.forge.body = line.forge.body.replace("- change b", "- change c")
    assert _actions() == [["design_changed"]]


class _AnswerClient:
    repo = "o/r"

    def graphql(self, query, variables=None):
        return {"viewer": {"login": "bot"}}

    def __init__(self, forge, andon):
        from issuesmith.andon import to_comment

        self.forge = forge
        self.comments = [{"author": "bot", "body": to_comment(andon), "created_at": "2026-01-01T00:00:00Z"}]
        self.posted: list[str] = []

    def list_issues(self, label=None, state=None):
        if label and label.startswith("issuesmith:andon-"):
            return [{"number": ISSUE}]
        return []

    def get_issue_comments(self, number):
        return self.comments

    def issue_comment(self, number, body):
        self.posted.append(body)
        self.comments.append({"author": "bot", "body": body, "created_at": "2026-01-02T00:00:00Z"})

    def issue_get(self, number, fields=None):
        return self.forge.issue_get(number, fields)


@pytest.fixture
def answering(line, monkeypatch, tmp_path):  # noqa: F811
    import issuesmith.andon as andon_mod

    projected: list[int] = []
    monkeypatch.setattr(andon_mod, "project_issue", lambda *a, **k: projected.append(a[1]) or ([], []))
    resumed: list[tuple] = []
    monkeypatch.setattr(andon_mod, "resume", lambda issue, **k: resumed.append((issue, k)) or 0)
    monkeypatch.setattr(andon_mod, "resume_blockers", lambda *a, **k: [])
    client = _AnswerClient(line.forge, _andon())
    return SimpleNamespace(
        line=line, client=client, projected=projected, resumed=resumed, metrics=tmp_path / "m.jsonl"
    )


@pytest.mark.parametrize(
    "action", ["resume", "resume_from_implement", "premise_confirmed", "widen:src/b.py"]
)
def test_answer_refuses_resume_while_design_changed(answering, action):
    from issuesmith.andon import ResumeBlockedError, answer, list_open

    line = answering.line
    line.forge.body = line.forge.body.replace("- change b", "- change c")
    with pytest.raises(ResumeBlockedError) as info:
        answer(answering.client, _andon().id, action, metrics_path=answering.metrics)
    exc = info.value
    assert "design changed since the worktree was created" in exc.message
    assert "design_changed" in exc.hint
    assert answering.client.posted == []
    assert answering.projected == []
    assert not answering.metrics.exists()
    assert answering.resumed == []
    assert [a.id for a in list_open(answering.client)] == [_andon().id]


def test_answer_design_changed_still_rebuilds(answering):
    from issuesmith.andon import answer

    line = answering.line
    line.forge.body = line.forge.body.replace("- change b", "- change c")
    assert answer(answering.client, _andon().id, "design_changed", metrics_path=answering.metrics) is None
    assert len(answering.client.posted) == 1
    assert not line.worktree.exists()


def test_answer_with_unchanged_design_resumes(answering):
    from issuesmith.andon import answer

    answer(answering.client, _andon().id, "resume", metrics_path=answering.metrics)
    assert len(answering.resumed) == 1


def test_answer_skips_design_check_when_body_unreadable(answering, caplog):
    from issuesmith.andon import answer

    def _boom(number, fields=None):
        raise RuntimeError("forge down")

    answering.client.issue_get = _boom
    with caplog.at_level("WARNING"):
        answer(answering.client, _andon().id, "resume", metrics_path=answering.metrics)
    assert "design check skipped" in caplog.text
    assert len(answering.resumed) == 1


def test_second_answer_is_refused_as_already_answered(answering):
    from issuesmith.andon import AndonNotFoundError, answer

    answer(answering.client, _andon().id, "resume", metrics_path=answering.metrics, answered_by="human")
    with pytest.raises(AndonNotFoundError) as info:
        answer(answering.client, _andon().id, "resume_from_implement", metrics_path=answering.metrics)
    assert "already answered" in str(info.value)
    assert "resume" in str(info.value)
    assert len(answering.client.posted) == 1
    assert len(answering.resumed) == 1


def test_changed_design_state_agrees_with_resume(line):  # noqa: F811
    from issuesmith.resume import changed_design_state

    assert changed_design_state(ISSUE, line.forge.body, from_step="implement") is None
    changed = line.forge.body.replace("- change b", "- change c")
    assert changed_design_state(ISSUE, changed, from_step="implement") == "mismatch"
