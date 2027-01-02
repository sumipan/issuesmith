"""CLI: andon list/answer, andon/labels/milestone argument errors, read-only mode."""

from __future__ import annotations

import json

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import AndonRecord, list_open, raise_andon
from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import reset_config_cache

ISSUE_TITLE = "work item"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "exec_jsonl": str(tmp_path / "exec.jsonl"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def run(argv, capsys):
    with pytest.raises(SystemExit) as info:
        main(argv)
    captured = capsys.readouterr()
    return info.value.code, captured.out, captured.err


def raise_decision(kind="decision", step="review", options=("approve", "reject")):
    client = get_forge()
    number = client.issue_create(ISSUE_TITLE, "body")
    andon = AndonRecord(
        id=f"issuesmith:{number}:{step}:0",
        kind=kind,
        issue=number,
        step=step,
        summary="needs a call",
        options=list(options),
    )
    raise_andon(client, andon)
    return client, andon


def assert_coded_error(err, code):
    assert f"error[{code}]" in err
    assert any(line.startswith("hint:") for line in err.splitlines())


def test_andon_list_prints_open_andons(env, capsys):
    _client, andon = raise_decision()
    code, out, _err = run(["andon", "list"], capsys)
    assert code == 0
    assert andon.id in out
    assert f"issue #{andon.issue}" in out
    assert andon.summary in out


def test_andon_list_reports_when_nothing_is_open(env, capsys):
    code, out, _err = run(["andon", "list"], capsys)
    assert code == 0
    assert "no open andons" in out


def test_andon_list_json_contains_open_records(env, capsys):
    _client, andon = raise_decision()
    for extra in ([], ["--all"]):
        code, out, _err = run(["andon", "list", "--json", *extra], capsys)
        assert code == 0
        records = json.loads(out)
        assert [r["id"] for r in records] == [andon.id]
        assert records[0]["issue"] == andon.issue


def _store_issueless():
    from issuesmith.queue_store import QueueStore

    QueueStore().set_observe_open_andons(
        [{"id": "observe:0:main_red:0", "kind": "broken", "summary": "red", "evidence": "e"}],
        now="2026-01-01T00:00:00+00:00",
    )


def test_andon_list_json_adds_issueless_record_and_answer_refuses_it(env, capsys):
    _client, andon = raise_decision()
    _store_issueless()
    for extra in ([], ["--all"]):
        code, out, _err = run(["andon", "list", "--json", *extra], capsys)
        assert code == 0
        records = json.loads(out)
        assert [r["id"] for r in records] == [andon.id, "observe:0:main_red:0"]
        assert records[0]["issue"] == andon.issue
        assert records[1]["issue"] == 0 and records[1]["actions"] == []
        assert records[1]["step"] == "observe" and records[1]["notes"] == {}
        assert records[1]["raised_at"] == "2026-01-01T00:00:00+00:00"
    code, out, _err = run(["andon", "list"], capsys)
    assert "observe:0:main_red:0\tbroken\tno issue\tred" in out
    code, _out, err = run(
        ["andon", "answer", "observe:0:main_red:0", "resume", "--by", "human"], capsys
    )
    assert code != 0
    assert_coded_error(err, "INVALID_VALUE")


def test_andon_list_orders_decisions_before_blocked(env, capsys):
    raise_decision(kind="blocked", step="implement", options=())
    _client, decision = raise_decision()
    code, out, _err = run(["andon", "list", "--json"], capsys)
    assert code == 0
    assert json.loads(out)[0]["id"] == decision.id


def test_andon_answer_posts_comment_and_prints_confirmation(env, capsys):
    client, andon = raise_decision()
    code, out, _err = run(["andon", "answer", andon.id, "approve", "--by", "human"], capsys)
    assert code == 0
    assert f"answered {andon.id} with: approve" in out
    bodies = [c["body"] for c in client.get_issue_comments(andon.issue)]
    assert any("approve" in b and andon.id in b for b in bodies[1:])
    code, out, _err = run(["andon", "list"], capsys)
    assert "no open andons" in out


def test_andon_answer_failed_widen_exits_with_failed_error_and_hint(env, capsys):
    client, andon = raise_decision(options=("widen:a.py", "reject"))
    code, _out, err = run(["andon", "answer", andon.id, "widen:a.py", "--by", "human"], capsys)
    assert code == 1
    assert "error[FAILED]" in err and "widen failed" in err
    assert any(line.startswith("hint:") for line in err.splitlines())


def test_andon_answer_reject_closes_the_issue(env, capsys):
    client, andon = raise_decision()
    code, out, _err = run(["andon", "answer", andon.id, "reject", "--by", "human"], capsys)
    assert code == 0
    assert f"answered {andon.id} with: reject" in out
    assert client.issue_get(andon.issue)["state"].lower() == "closed"


def test_andon_answer_unknown_id_reports_not_found(env, capsys):
    code, _out, err = run(["andon", "answer", "missing:1:x:0", "approve", "--by", "human"], capsys)
    assert code == ERROR_EXIT["NOT_FOUND"]
    assert_coded_error(err, "NOT_FOUND")


def test_andon_answer_rejects_action_outside_offered_choices(env, capsys):
    client, andon = raise_decision()
    before = len(list(client.get_issue_comments(andon.issue)))
    code, _out, err = run(["andon", "answer", andon.id, "not-an-option", "--by", "human"], capsys)
    assert code == ERROR_EXIT["INVALID_VALUE"]
    assert_coded_error(err, "INVALID_VALUE")
    assert len(list(client.get_issue_comments(andon.issue))) == before
    assert [a.id for a in list_open(client)] == [andon.id]


@pytest.mark.parametrize("action", ["widen:a.py", "reject", "resume_from_review"])
def test_andon_answer_accepts_documented_forms(env, capsys, monkeypatch, action):
    import issuesmith.andon as andon_mod

    _client, andon = raise_decision(options=("approve",))
    monkeypatch.setattr(andon_mod, "resume_blockers", lambda *a, **k: [])
    monkeypatch.setattr(andon_mod, "_call_resume_hook", lambda *a, **k: None)
    code, out, err = run(["andon", "answer", andon.id, action, "--by", "human"], capsys)
    assert code == 0, err
    assert f"answered {andon.id} with: {action}" in out


def test_auto_answer_apply_accepts_rule_action_not_offered(env, tmp_config, capsys, monkeypatch):
    data = yaml.safe_load(tmp_config.read_text())
    data["andon"] = {
        "auto_answer": [{"name": "acker", "match": {"rule_id": "x.rule"}, "action": "ack"}]
    }
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    client = get_forge()
    number = client.issue_create(ISSUE_TITLE, "body")
    andon = AndonRecord(
        id=f"issuesmith:{number}:review:0",
        kind="decision",
        issue=number,
        step="review",
        summary="needs a call",
        options=["approve"],
        rule_id="x.rule",
    )
    raise_andon(client, andon)
    code, _out, err = run(["andon", "auto-answer", "--apply"], capsys)
    assert code == 0, err
    assert list_open(client) == []


def test_andon_without_subcommand_is_a_missing_argument(env, capsys):
    code, _out, err = run(["andon"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


def test_andon_answer_without_action_is_a_contract_error(env, capsys):
    code, _out, err = run(["andon", "answer", "some-id"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


@pytest.mark.parametrize("command", ["labels", "milestone"])
def test_command_without_subcommand_is_a_missing_argument(env, capsys, command):
    code, _out, err = run([command], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


@pytest.mark.parametrize("argv", [["labels", "reset"], ["milestone", "status"]])
def test_subcommand_without_issue_number_is_a_contract_error(env, capsys, argv):
    code, _out, err = run(argv, capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


def test_labels_reset_prints_removed_labels(env, capsys):
    client = get_forge()
    number = client.issue_create(ISSUE_TITLE, "body", labels=["issuesmith:andon-decision"])
    code, _out, _err = run(["labels", "reset", str(number)], capsys)
    assert code == 0
    labels = [lb["name"] for lb in client.issue_get(number)["labels"]]
    assert "issuesmith:andon-decision" not in labels


@pytest.mark.parametrize(
    "argv",
    [["andon", "answer", "x", "y"], ["labels", "reset", "1"]],
)
def test_read_only_mode_refuses_writing_commands(env, monkeypatch, capsys, argv):
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    code, _out, err = run(argv, capsys)
    assert code == ERROR_EXIT["READ_ONLY"]
    assert_coded_error(err, "READ_ONLY")


def test_read_only_mode_still_runs_reading_commands(env, monkeypatch, capsys):
    _client, andon = raise_decision()
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    code, out, _err = run(["andon", "list"], capsys)
    assert code == 0
    assert andon.id in out
    code, out, _err = run(["config", "show"], capsys)
    assert code == 0
    assert json.loads(out)["label_namespace"]


@pytest.mark.parametrize(
    "argv",
    [
        ["queue", "dispatch"],
        ["queue", "--help"],
        ["gh", "issue"],
        ["gh", "issue", "create"],
        ["verify", "design"],
        ["config", "extract-line", "develop", "dest"],
        ["milestone", "resume", "1"],
    ],
)
def test_read_only_mode_refuses_commands_outside_the_reading_set(env, monkeypatch, capsys, argv):
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    code, _out, err = run(argv, capsys)
    assert code == ERROR_EXIT["READ_ONLY"]
    assert "error[READ_ONLY]" in err


def test_read_only_mode_allows_help_for_listed_commands(env, monkeypatch, capsys):
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    code, out, _err = run(["andon", "--help"], capsys)
    assert code == 0
    assert "answer" in out


def test_read_only_mode_allows_gate_preflight(env, monkeypatch, tmp_path, capsys):
    body = tmp_path / "body.md"
    body.write_text("text\n", encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    code, out, _err = run(["gate-preflight", "--step", "design", "--body-file", str(body)], capsys)
    assert code == 0
    assert json.loads(out)["step"] == "design"


def test_main_without_command_is_a_missing_argument(env, capsys):
    code, _out, err = run([], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


def test_main_help_lists_commands(env, capsys):
    code, out, _err = run(["--help"], capsys)
    assert code == 0
    assert "andon" in out and "queue" in out
    assert "lanes" not in out


def test_main_unknown_command_suggests_a_near_match(env, capsys):
    code, _out, err = run(["andonn"], capsys)
    assert code == ERROR_EXIT["UNKNOWN_COMMAND"]
    assert_coded_error(err, "UNKNOWN_COMMAND")
    assert "andon" in err


def test_labels_reconcile_runs_against_the_forge(env, capsys):
    get_forge().issue_create(ISSUE_TITLE, "body")
    code, _out, err = run(["labels", "reconcile", "--json"], capsys)
    assert code == 0
    assert "error[" not in err


def test_observe_json_lists_events_and_apply_reports_actions(env, capsys):
    get_forge().issue_create(ISSUE_TITLE, "body")
    code, out, _err = run(["observe", "--json"], capsys)
    assert code == 0
    assert isinstance(json.loads(out), list)
    code, out, _err = run(["observe", "--apply"], capsys)
    assert code == 0
    assert "applied" in out and "action(s)" in out


@pytest.mark.parametrize("argv", [["metrics"], ["metrics", "nope"]])
def test_metrics_without_known_subcommand_is_a_coded_error(env, capsys, argv):
    code, _out, err = run(argv, capsys)
    assert code == ERROR_EXIT["UNKNOWN_COMMAND"]
    assert_coded_error(err, "UNKNOWN_COMMAND")


def test_milestone_status_json_for_a_plain_issue(env, capsys):
    number = get_forge().issue_create(ISSUE_TITLE, "body")
    code, out, _err = run(["milestone", "status", str(number), "--json"], capsys)
    assert code == 0
    status = json.loads(out)
    assert status["parent"] == number
    assert status["children"] == []


def test_milestone_status_json_config_error_is_json_on_stdout(env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "missing.yaml"))
    reset_config_cache()
    code, out, _err = run(["milestone", "status", "1", "--json"], capsys)
    assert code == ERROR_EXIT["NOT_FOUND"]
    error = json.loads(out)["error"]
    assert error["code"] == "NOT_FOUND"
    assert error["message"]
    assert error["hint"]


def test_doctor_json_reports_named_checks(env, capsys):
    code, out, _err = run(["doctor", "--json"], capsys)
    checks = json.loads(out)
    assert code == 0
    assert checks and all({"name", "ok", "detail"} <= set(c) for c in checks)


# --- andon answer: --by resolution ------------------------------------------


def _assert_by_required(client, andon, env, capsys, before):
    code, _out, err = run(["andon", "answer", andon.id, "approve"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")
    hint = next(line for line in err.splitlines() if line.startswith("hint:"))
    assert "--by agent" in hint
    assert "--by human" in hint
    code, out, _err = run(["andon", "list", "--json"], capsys)
    assert [r["id"] for r in json.loads(out)] == [andon.id]
    assert len(client.get_issue_comments(andon.issue)) == before
    metrics = env / "metrics.jsonl"
    assert "andon_answered" not in (metrics.read_text() if metrics.exists() else "")


def test_andon_answer_without_by_fails_when_stdin_is_not_a_terminal(env, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.cli._stdin_is_terminal", lambda: False)
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
    client, andon = raise_decision()
    before = len(client.get_issue_comments(andon.issue))
    _assert_by_required(client, andon, env, capsys, before)


def test_andon_answer_without_by_defaults_to_human_on_a_terminal(env, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.cli._stdin_is_terminal", lambda: True)
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
    client, andon = raise_decision()
    code, _out, _err = run(["andon", "answer", andon.id, "approve"], capsys)
    assert code == 0
    bodies = [c["body"] for c in client.get_issue_comments(andon.issue)]
    assert any("<!-- andon-answered-by: human -->" in b for b in bodies)


def test_andon_answer_without_by_fails_on_a_terminal_inside_a_dag_job(env, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.cli._stdin_is_terminal", lambda: True)
    monkeypatch.setenv("GHDAG_TASK_UUID", "abc")
    client, andon = raise_decision()
    before = len(client.get_issue_comments(andon.issue))
    _assert_by_required(client, andon, env, capsys, before)


@pytest.mark.parametrize("by", ["agent", "human"])
def test_andon_answer_with_by_works_without_a_terminal(env, monkeypatch, capsys, by):
    monkeypatch.setattr("issuesmith.cli._stdin_is_terminal", lambda: False)
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
    client, andon = raise_decision()
    code, _out, _err = run(["andon", "answer", andon.id, "approve", "--by", by], capsys)
    assert code == 0
    bodies = [c["body"] for c in client.get_issue_comments(andon.issue)]
    assert any(f"<!-- andon-answered-by: {by} -->" in b for b in bodies)


def test_andon_answer_failed_redirected_widen_hint_names_redirect_step(env, capsys, monkeypatch):
    client = get_forge()
    number = client.issue_create(
        ISSUE_TITLE, "```yaml\ntarget_repo: o/r\nallow_paths:\n  - a.py\n```\n"
    )
    andon = AndonRecord(
        id=f"issuesmith:{number}:review:0",
        kind="decision",
        issue=number,
        step="review",
        summary="needs a call",
        options=["widen:b.py", "reject"],
    )
    raise_andon(client, andon)

    class _Blocker:
        def __init__(self, step_name):
            self.step_name = step_name
            self.status = "failed"

    monkeypatch.setattr(
        "issuesmith.andon.resume_blockers",
        lambda issue, step: [_Blocker("implement")] if step == "review" else [],
    )
    monkeypatch.setattr("issuesmith.andon.resume", lambda *a, **k: 1)
    code, _out, err = run(["andon", "answer", andon.id, "widen:b.py", "--by", "human"], capsys)
    assert code == 1
    assert "error[FAILED]" in err
    hint = next(line for line in err.splitlines() if line.startswith("hint:"))
    assert "--from implement" in hint


def test_answer_refused_for_changed_design_prints_hint(env, capsys, monkeypatch):
    client, andon = raise_decision(step="implement")
    monkeypatch.setattr("issuesmith.andon.changed_design_state", lambda *a, **k: "mismatch")
    code, _out, err = run(["andon", "answer", andon.id, "resume", "--by", "human"], capsys)
    assert code == 1
    assert "error[FAILED]" in err
    assert "design changed since the worktree was created" in err
    assert any(
        line.startswith("hint:") and "design_changed" in line for line in err.splitlines()
    )
    assert [a.id for a in __import__("issuesmith.andon", fromlist=["list_open"]).list_open(client)] == [
        andon.id
    ]


def test_auto_answer_apply_text_shows_resume_failed_summary(env, capsys, monkeypatch):
    import issuesmith.andon as andon_mod

    def _apply(client, plan):
        plan.escalations.append(
            {
                "kind": "resume_failed",
                "issue": 5,
                "andon_id": "a",
                "rule": "r",
                "summary": "resume of step implement failed",
            }
        )
        return plan

    monkeypatch.setattr(andon_mod, "apply_auto_answers", _apply)
    code, out, _err = run(["andon", "auto-answer", "--apply"], capsys)
    assert code == 0
    assert "escalation resume_failed issue #5: resume of step implement failed" in out
