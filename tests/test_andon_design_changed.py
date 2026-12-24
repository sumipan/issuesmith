"""The ``design_changed`` andon action rebuilds a worktree whose recorded design no longer matches."""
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

    comments = [{"body": to_comment(_andon()), "created_at": "2026-01-01T00:00:00Z"}]

    class _Client:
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
