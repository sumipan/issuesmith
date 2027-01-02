"""Agent may resume issue_design andons after the Issue body was edited."""
from __future__ import annotations

import json
import logging

import pytest
import yaml

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
ISSUE = 42
ANDON_ID = f"issuesmith:{ISSUE}:design:0"
RAISED_AT = "2026-01-01T12:00:00Z"
EDITED_AFTER = "2026-01-01T13:00:00Z"
EDITED_BEFORE = "2026-01-01T11:00:00Z"


def _write_config(tmp_path, pytestconfig, **andon_overrides) -> str:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    andon = dict(data.get("andon") or {})
    if "agent_answer" in andon_overrides:
        andon["agent_answer"] = {
            **(andon.get("agent_answer") or {}),
            **andon_overrides["agent_answer"],
        }
    for key, value in andon_overrides.items():
        if key != "agent_answer":
            andon[key] = value
    if andon:
        data["andon"] = andon
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    return str(path)


@pytest.fixture
def config_env(tmp_path, pytestconfig, monkeypatch, request):
    from issuesmith.config import reset_config_cache

    after_edit = getattr(request, "param", False)
    overrides = {}
    if after_edit:
        overrides = {"agent_answer": {"after_issue_edit": True}}
    path = _write_config(tmp_path, pytestconfig, **overrides)
    monkeypatch.setenv("ISSUESMITH_CONFIG", path)
    reset_config_cache()
    yield after_edit
    reset_config_cache()


def _issue_design_andon(**kwargs):
    from issuesmith.andon import AndonRecord

    defaults = dict(
        id=ANDON_ID,
        kind="blocked",
        issue=ISSUE,
        step="design",
        summary="design gate failed",
        facts={
            "failed_step": "design",
            "trigger": "non_repairable",
            "issue_gate_rule_ids": ["design_lint"],
            "rule_ids": ["design_lint"],
        },
    )
    defaults.update(kwargs)
    return AndonRecord(**defaults)


def _unknown_andon():
    from issuesmith.andon import AndonRecord

    return AndonRecord(
        id=f"issuesmith:{ISSUE}:implement:0",
        kind="broken",
        issue=ISSUE,
        step="implement",
        summary="engine error",
        facts={"failed_step": "implement", "failure_class": "ENGINE_ERROR"},
    )


def _agent_flags(actions):
    return {a["action"]: a.get("agent_may_answer") for a in actions}


@pytest.mark.parametrize("config_env", [False], indirect=True)
def test_default_config_ignores_edit_timestamps(config_env):
    from issuesmith.andon import answer_actions

    andon = _issue_design_andon()
    actions = answer_actions(
        andon, raised_at=RAISED_AT, issue_edited_at=EDITED_AFTER
    )
    assert all(a.get("agent_may_answer") is False for a in actions)


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_issue_design_resume_true_when_edited_after_andon(config_env):
    from issuesmith.andon import answer_actions

    actions = answer_actions(
        _issue_design_andon(),
        raised_at=RAISED_AT,
        issue_edited_at=EDITED_AFTER,
    )
    flags = _agent_flags(actions)
    assert flags.get("resume_from_design") is True
    assert flags.get("reject") is False


@pytest.mark.parametrize("config_env", [True], indirect=True)
@pytest.mark.parametrize(
    "edited_at",
    [EDITED_BEFORE, RAISED_AT, None, "not-a-date"],
)
def test_no_agent_answer_when_not_edited_after(config_env, edited_at):
    from issuesmith.andon import answer_actions

    actions = answer_actions(
        _issue_design_andon(),
        raised_at=RAISED_AT,
        issue_edited_at=edited_at,
    )
    assert all(a.get("agent_may_answer") is False for a in actions)


@pytest.mark.parametrize("config_env", [True], indirect=True)
@pytest.mark.parametrize("raised_at", [None, "bad"])
def test_no_agent_answer_when_raised_at_bad(config_env, raised_at):
    from issuesmith.andon import answer_actions

    actions = answer_actions(
        _issue_design_andon(),
        raised_at=raised_at,
        issue_edited_at=EDITED_AFTER,
    )
    assert all(a.get("agent_may_answer") is False for a in actions)


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_prior_agent_answer_blocks_agent_resume(config_env):
    from issuesmith.andon import answer_actions

    actions = answer_actions(
        _issue_design_andon(),
        raised_at=RAISED_AT,
        issue_edited_at=EDITED_AFTER,
        prior_agent_answers=1,
    )
    assert all(a.get("agent_may_answer") is False for a in actions)


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_reject_redesign_split_stay_false(config_env):
    from issuesmith.andon import answer_actions

    andon = _issue_design_andon(options=["redesign", "split"])
    actions = answer_actions(
        andon,
        raised_at=RAISED_AT,
        issue_edited_at=EDITED_AFTER,
    )
    flags = _agent_flags(actions)
    assert flags.get("resume_from_design") is True
    assert flags.get("redesign") is False
    assert flags.get("split") is False

    default_reject = answer_actions(
        _issue_design_andon(),
        raised_at=RAISED_AT,
        issue_edited_at=EDITED_AFTER,
    )
    assert _agent_flags(default_reject).get("reject") is False


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_unknown_cause_unchanged_transient_may_answer(config_env):
    from issuesmith.andon import answer_actions

    transient = answer_actions(
        _unknown_andon(),
        raised_at=RAISED_AT,
        issue_edited_at=EDITED_AFTER,
    )
    baseline = answer_actions(_unknown_andon())
    assert _agent_flags(transient) == _agent_flags(baseline)
    assert any(a.get("agent_may_answer") for a in baseline)


def _answer_body(andon_id: str, *, answered_by: str = "agent") -> str:
    return (
        "<!-- andon-answer -->\n"
        f"<!-- andon-answer-id: {andon_id} -->\n"
        "<!-- andon-answer-action: resume_from_design -->\n"
        f"<!-- andon-answered-by: {answered_by} -->\n"
        "answered\n"
    )


class _ListClient:
    repo = "o/r"

    def __init__(
        self,
        andon,
        *,
        comments: list[dict] | None = None,
        last_edited_at: str | None = EDITED_AFTER,
        graphql_error: bool = False,
    ):
        from issuesmith.andon import to_comment

        self.andon = andon
        self.comments = comments or [
            {"author": "bot", "body": to_comment(andon), "created_at": RAISED_AT},
        ]
        self.last_edited_at = last_edited_at
        self.graphql_error = graphql_error
        self.graphql_calls = 0

    def list_issues(self, label=None, state=None):
        if label and ":andon-" in label:
            return [{"number": self.andon.issue, "body": ""}]
        return []

    def get_issue_comments(self, number):
        return self.comments

    def graphql(self, query, variables=None):
        if "viewer" in query:
            return {"viewer": {"login": "bot"}}
        self.graphql_calls += 1
        if self.graphql_error:
            raise RuntimeError("graphql down")
        return {
            "repository": {
                "issue": {"lastEditedAt": self.last_edited_at},
            }
        }


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_list_open_records_sets_agent_may_answer_via_graphql(config_env):
    from issuesmith.andon import list_open_records

    client = _ListClient(_issue_design_andon())
    records = list_open_records(client)
    assert client.graphql_calls == 1
    resume = next(a for a in records[0]["actions"] if a["action"] == "resume_from_design")
    assert resume.get("agent_may_answer") is True


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_list_prior_agent_answer_in_comments(config_env):
    from issuesmith.andon import list_open_records, to_comment

    andon = _issue_design_andon()
    comments = [
        {"author": "bot", "body": _answer_body(andon.id), "created_at": EDITED_BEFORE},
        {"author": "bot", "body": to_comment(andon), "created_at": RAISED_AT},
    ]
    client = _ListClient(andon, comments=comments)
    records = list_open_records(client)
    assert all(a.get("agent_may_answer") is False for a in records[0]["actions"])


@pytest.mark.parametrize("config_env", [False], indirect=True)
def test_list_skips_graphql_when_setting_off(config_env):
    from issuesmith.andon import list_open_records

    client = _ListClient(_issue_design_andon())
    list_open_records(client)
    assert client.graphql_calls == 0


@pytest.mark.parametrize("config_env", [True], indirect=True)
def test_list_graphql_failure_logs_warning(config_env, caplog):
    from issuesmith.andon import list_open_records

    client = _ListClient(_issue_design_andon(), graphql_error=True)
    with caplog.at_level(logging.WARNING):
        records = list_open_records(client)
    assert "GraphQL failed" in caplog.text
    assert all(a.get("agent_may_answer") is False for a in records[0]["actions"])


def test_config_after_issue_edit_defaults_and_loads(pytestconfig, tmp_path):
    from issuesmith.config import ConfigError, load_config

    path = _write_config(tmp_path, pytestconfig)
    assert load_config(path).andon.agent_answer.after_issue_edit is False

    enabled_dir = tmp_path / "enabled"
    enabled_dir.mkdir()
    path2 = _write_config(
        enabled_dir,
        pytestconfig,
        agent_answer={"after_issue_edit": True},
    )
    assert load_config(path2).andon.agent_answer.after_issue_edit is True

    bad = tmp_path / "bad.yaml"
    bad.write_text(
        yaml.safe_dump(
            {
                **yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text()),
                "andon": {"agent_answer": {"after_issue_edit": "yes"}},
            }
        )
    )
    with pytest.raises(ConfigError) as exc:
        load_config(bad)
    assert "andon.agent_answer.after_issue_edit must be a bool" in exc.value.message

    unknown = tmp_path / "unknown.yaml"
    unknown.write_text(
        yaml.safe_dump(
            {
                **yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text()),
                "andon": {"agent_answer": {"extra": True}},
            }
        )
    )
    with pytest.raises(ConfigError) as exc2:
        load_config(unknown)
    assert "andon.agent_answer" in exc2.value.message


def test_schema_and_readme_document_after_issue_edit(pytestconfig):
    schema_path = pytestconfig.rootpath / "src/issuesmith/schemas/issuesmith-config.schema.json"
    readme = (pytestconfig.rootpath / "README.md").read_text()
    schema = json.loads(schema_path.read_text())
    prop = (
        schema["properties"]["andon"]["properties"]["agent_answer"]["properties"][
            "after_issue_edit"
        ]
    )
    assert prop["type"] == "boolean"
    assert prop["default"] is False
    assert "| `andon.agent_answer.after_issue_edit` | `false` |" in readme

@pytest.mark.parametrize("config_env", [False, True], indirect=True)
def test_design_not_needed_is_never_answered_by_an_agent(config_env):
    from issuesmith.andon import answer_actions

    andon = _issue_design_andon(
        kind="decision",
        rule_id="design.not_needed",
        options=["reject", "premise_confirmed", "resume_from_design"],
    )
    actions = answer_actions(andon, raised_at=RAISED_AT, issue_edited_at=EDITED_AFTER)

    flags = _agent_flags(actions)
    assert set(flags) >= {"reject", "premise_confirmed", "resume_from_design"}
    assert not any(flags.values())
