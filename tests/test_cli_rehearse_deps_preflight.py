"""CLI: rehearse, deps check, preexisting-failures, gate-preflight --step errors, andon paths."""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import env as env_vars
from issuesmith import gates as gates_mod
from issuesmith import resume as resume_mod
from issuesmith.andon import AndonRecord, list_open_records, raise_andon
from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import get_config, reset_config_cache
from issuesmith.gate_registry import Violation
from issuesmith.gates import GateEntry
from issuesmith.preexisting_failures import record_path
from issuesmith.queue_store import QueueStore

RULE_NAME = "auto-rule"
MATCH_STEP = "review"
MATCH_RULE = "design_lint"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "exec_jsonl": str(tmp_path / "jobs" / "exec.jsonl"),
            "done_dir": str(tmp_path / "jobs" / "done"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_config


def configure(env_config, **updates):
    data = yaml.safe_load(env_config.read_text())
    for dotted, value in updates.items():
        node = data
        *parents, leaf = dotted.split(".")
        for key in parents:
            node = node.setdefault(key, {})
        node[leaf] = value
    env_config.write_text(yaml.safe_dump(data))
    reset_config_cache()


def run(argv, capsys):
    with pytest.raises(SystemExit) as info:
        main(argv)
    captured = capsys.readouterr()
    return info.value.code, captured.out, captured.err


def assert_coded_error(err, code):
    assert f"error[{code}]" in err
    assert any(line.startswith("hint:") for line in err.splitlines())


# --- rehearse check-steps --------------------------------------------------

_REVIEW = {
    "role": "review",
    "template": "review.md",
    "success_status": "REVIEW_PASS",
    "failure_status": "REVIEW_FAILED",
}


@pytest.fixture
def rehearse_config(tmp_path, monkeypatch):
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "review.md").write_text("Review issue $issue_number\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))

    def _write(steps):
        data = {
            "repo": "o/a",
            "supported_repos": ["o/a"],
            "phases": [
                {"name": "p", "role": "implementation", "entry_step": "work", "handler": "develop"}
            ],
            "paths": {"template_dir": str(templates)},
            "engines": {"review": {"heavy": [["claude", "claude-opus-5-5"]]}},
            "steps": {"work": {"module": "x.y"}, **steps},
        }
        path = tmp_path / "rehearse.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        monkeypatch.setenv(env_vars.CONFIG, str(path))
        reset_config_cache()
        return str(path)

    return _write


CHECK_STEP = {"chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]}}


def test_rehearse_check_steps_prints_one_line_per_scenario(env, rehearse_config, capsys):
    path = rehearse_config(CHECK_STEP)
    code, out, _err = run(["rehearse", "check-steps", "--config", path], capsys)
    lines = out.splitlines()
    assert code == 0
    assert len(lines) == 2
    for line in lines:
        assert "step_id=chk" in line
        assert "scenario=" in line
        assert "matched=true" in line


def test_rehearse_check_steps_json_has_result_fields(env, rehearse_config, capsys):
    path = rehearse_config(CHECK_STEP)
    code, out, _err = run(["rehearse", "check-steps", "--config", path, "--json"], capsys)
    results = json.loads(out)["results"]
    assert code == 0
    assert len(results) == 2
    for row in results:
        assert {"step_id", "scenario", "expected", "actual", "matched", "skipped_gates"} <= set(row)
        assert row["matched"] is True
        assert row["skipped_gates"] == ["pr_scope"]


UNSUPPORTED_STEP = {
    "chk": {
        "module": "x.y",
        "check_of": "work",
        "requires": ["pr_scope"],
        "accepts": ["ac_complete"],
    }
}


def test_rehearse_check_steps_unsupported_scenario_fails(env, rehearse_config, capsys):
    path = rehearse_config(UNSUPPORTED_STEP)
    code, out, _err = run(["rehearse", "check-steps", "--config", path], capsys)
    assert code == 1
    for line in out.splitlines():
        assert "actual=unsupported" in line
        assert "detail=" in line
    code, out, _err = run(["rehearse", "check-steps", "--config", path, "--json"], capsys)
    assert code == 1
    assert {row["actual"] for row in json.loads(out)["results"]} == {"unsupported"}


def test_rehearse_check_steps_rejects_config_the_loader_refuses(env, rehearse_config, capsys):
    path = rehearse_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["review"],
                "accepts": ["ac_complete"],
            }
        }
    )
    code, _out, err = run(["rehearse", "check-steps", "--config", path], capsys)
    assert code == ERROR_EXIT["CONFIG_ERROR"]
    assert "error[CONFIG_ERROR]" in err


def test_rehearse_check_steps_json_missing_config_reports_not_found(env, tmp_path, capsys):
    path = str(tmp_path / "missing.yaml")
    code, out, _err = run(["rehearse", "check-steps", "--config", path, "--json"], capsys)
    assert code == 1
    error = json.loads(out)["error"]
    assert error["code"] == "NOT_FOUND"
    assert error["hint"]


def test_rehearse_check_steps_json_loader_refusal_is_json(env, rehearse_config, capsys):
    path = rehearse_config(
        {
            "chk": {
                "module": "x.y",
                "check_of": "work",
                "requires": ["review"],
                "accepts": ["ac_complete"],
            }
        }
    )
    code, out, _err = run(["rehearse", "check-steps", "--config", path, "--json"], capsys)
    assert code == ERROR_EXIT["CONFIG_ERROR"]
    assert {"code", "message", "hint"} <= set(json.loads(out)["error"])


def _boom(*_a, **_k):
    raise RuntimeError("boom")


def test_rehearse_check_steps_json_other_failure_is_failed(env, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.ops.rehearse.rehearse_check_steps", _boom)
    code, out, _err = run(["rehearse", "check-steps", "--json"], capsys)
    assert code == ERROR_EXIT["FAILED"]
    error = json.loads(out)["error"]
    assert error["code"] == "FAILED"
    assert "boom" in error["message"]
    assert error["hint"]


def test_rehearse_check_steps_other_failure_plain_text_unchanged(env, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.ops.rehearse.rehearse_check_steps", _boom)
    code, out, err = run(["rehearse", "check-steps"], capsys)
    assert code == 1
    assert err.startswith("error[FAILED]: rehearse check-steps failed: boom")
    assert not any(x.startswith("hint:") for x in err.splitlines())
    assert out == ""


def test_rehearse_check_steps_without_check_steps_reports_no_target(env, rehearse_config, capsys):
    path = rehearse_config({})
    code, out, _err = run(["rehearse", "check-steps", "--config", path], capsys)
    assert code == 0
    assert "target=none" in out
    code, out, _err = run(["rehearse", "check-steps", "--config", path, "--json"], capsys)
    assert code == 0
    assert json.loads(out) == {"results": []}


# --- deps check -------------------------------------------------------------


def test_deps_check_reflects_dependency_state(env, capsys):
    client = get_forge()
    heading = get_config().sections["dependencies"]
    dep = client.issue_create("dependency", "body")
    main_issue = client.issue_create("dependent", f"## {heading}\n\n- #{dep}\n")
    code, out, _err = run(["deps", "check", str(main_issue)], capsys)
    assert code == 0
    before = json.loads(out)
    assert before["deps_found"] == [dep]
    client.issue_close(dep)
    code, out, _err = run(["deps", "check", str(main_issue)], capsys)
    after = json.loads(out)
    assert code == 0
    assert after["deps_found"] == [dep]
    assert after["dep_statuses"][0]["state"] != before["dep_statuses"][0]["state"]
    assert (after["decision"], len(after["blocking_deps"])) != (
        before["decision"],
        len(before["blocking_deps"]),
    )


def test_deps_check_rejects_non_numeric_issue(env, capsys):
    code, _out, err = run(["deps", "check", "abc"], capsys)
    assert code != 0
    assert "error[" in err


def test_deps_check_json_matches_text_output(env, capsys):
    issue = get_forge().issue_create("main", "body")
    code, out, _err = run(["deps", "check", str(issue)], capsys)
    code_json, out_json, err_json = run(["deps", "check", str(issue), "--json"], capsys)
    assert (code_json, json.loads(out_json), err_json) == (code, json.loads(out), "")


def test_deps_check_json_reports_argument_error_as_json(env, capsys):
    code, out, err = run(["deps", "check", "abc", "--json"], capsys)
    assert code == ERROR_EXIT["INVALID_VALUE"]
    assert err == ""
    assert set(json.loads(out)["error"]) == {"code", "message", "hint"}


# --- preexisting-failures list ---------------------------------------------


def test_preexisting_failures_list_prints_recorded_test_id(env, capsys):
    path = record_path(get_config())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"test_id": "tests/x.py::test_old", "target_repo": "o/a"}) + "\n",
        encoding="utf-8",
    )
    code, out, _err = run(["preexisting-failures", "list"], capsys)
    assert code == 0
    assert "tests/x.py::test_old" in out


def test_preexisting_failures_list_reports_empty_ledger(env, capsys):
    code, out, _err = run(["preexisting-failures", "list"], capsys)
    assert code == 0
    assert out.strip()


def test_preexisting_failures_requires_subcommand(env, capsys):
    code, _out, err = run(["preexisting-failures"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


# --- gate-preflight --step --------------------------------------------------


@pytest.fixture
def body_file(tmp_path):
    path = tmp_path / "body.md"
    path.write_text("no metadata block here\n", encoding="utf-8")
    return path


def preflight(step, body_file, capsys):
    code, out, _err = run(["gate-preflight", "--step", step, "--body-file", str(body_file)], capsys)
    return code, json.loads(out)


def issue_gate_ids():
    return [
        gid
        for gid, entry in gates_mod.GATE_REGISTRY.items()
        if entry.input_kind == "issue" and gid != "deps"
    ]


def test_preflight_step_skips_deps_and_non_issue_gates(env, body_file, capsys):
    configure(env, **{"steps.prepare.requires": ["deps", "tests"]})
    code, payload = preflight("prepare", body_file, capsys)
    assert code == 0
    assert payload["violations"] == []
    assert payload["skipped"] == ["deps", "tests"]


def test_preflight_step_reports_unresolvable_gate_as_violation(env, body_file, monkeypatch, capsys):
    gate_id = issue_gate_ids()[0]
    configure(env, **{"steps.prepare.requires": [gate_id]})
    get_config()
    monkeypatch.delitem(gates_mod.GATE_REGISTRY, gate_id)
    code, payload = preflight("prepare", body_file, capsys)
    assert code == 1
    assert [v["gate"] for v in payload["violations"]] == [gate_id]
    assert payload["violations"][0]["severity"] == "fail"


class _RaisingGate:
    def check(self, body, labels):
        raise RuntimeError("boom")


class _CleanGate:
    def check(self, body, labels):
        return [
            Violation(
                rule_id="x.rule",
                severity="fail",
                message="m",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )
        ]


def test_preflight_step_turns_gate_failures_into_violations(env, body_file, monkeypatch, capsys):
    def explode(_ctx):
        raise RuntimeError("cannot build")

    raises, nobuild, flags = issue_gate_ids()[:3]
    monkeypatch.setitem(gates_mod.GATE_REGISTRY, raises, GateEntry("issue", lambda c: _RaisingGate()))
    monkeypatch.setitem(gates_mod.GATE_REGISTRY, nobuild, GateEntry("issue", explode))
    monkeypatch.setitem(gates_mod.GATE_REGISTRY, flags, GateEntry("issue", lambda c: _CleanGate()))
    configure(env, **{"steps.prepare.requires": [raises, nobuild, flags]})
    code, payload = preflight("prepare", body_file, capsys)
    assert code == 1
    by_gate = {v["gate"]: v for v in payload["violations"]}
    assert set(by_gate) == {raises, nobuild, flags}
    assert "boom" in by_gate[raises]["message"]
    assert "cannot build" in by_gate[nobuild]["message"]
    assert by_gate[flags]["rule_id"] == "x.rule"


# --- andon diagnose / auto-answer / answer -----------------------------------


def raise_andon_on(step=MATCH_STEP, kind="decision"):
    client = get_forge()
    number = client.issue_create("work item", "body")
    record = AndonRecord(
        id=f"issuesmith:{number}:{step}:0",
        kind=kind,
        issue=number,
        step=step,
        summary="needs a call",
        options=["approve", "reject"],
        rule_id=MATCH_RULE,
    )
    raise_andon(client, record)
    return client, record


def test_andon_diagnose_disabled_reports_nothing(env, capsys):
    configure(env, **{"andon.diagnose.enabled": False})
    raise_andon_on()
    code, out, _err = run(["andon", "diagnose"], capsys)
    assert code == 0
    assert out == ""
    code, out, _err = run(["andon", "diagnose", "--json"], capsys)
    assert code == 0
    assert json.loads(out) == {"bundled": [], "requested": [], "failures": []}


@pytest.fixture
def auto_rule(env):
    configure(
        env,
        **{
            "andon.auto_answer": [
                {"name": RULE_NAME, "match": {"rule_id": MATCH_RULE}, "action": "approve"}
            ]
        },
    )
    return get_config().andon.auto_answer[0]


def test_andon_auto_answer_plans_without_apply_and_answers_with_apply(env, auto_rule, capsys):
    client, record = raise_andon_on()
    code, out, _err = run(["andon", "auto-answer", "--json"], capsys)
    assert code == 0
    answers = json.loads(out)["answers"]
    assert [a["andon_id"] for a in answers] == [record.id]
    assert answers[0]["action"] == auto_rule.action
    assert [r["id"] for r in list_open_records(client)] == [record.id]

    code, out, _err = run(["andon", "auto-answer", "--apply"], capsys)
    assert code == 0
    assert record.id in out
    assert "action=" in out
    assert list_open_records(client) == []


def write_running_task(env, issue):
    cfg = get_config()
    cfg.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "idempotency_key": f"{cfg.label_namespace}:impl:{issue}:1",
        "uuid": f"task-{issue}",
        "depends": [],
        "annotations": {"step_name": "implement"},
    }
    cfg.paths.exec_jsonl.write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_auto_answer_skips_issues_with_active_work(env, auto_rule, capsys):
    _c, queued = raise_andon_on()
    _c, in_flight = raise_andon_on()
    _c, running = raise_andon_on()
    _c, idle = raise_andon_on()
    store = QueueStore()
    store.enqueue(
        issue=queued.issue,
        phase=get_config().phases[0].name,
        source="test",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
    )
    store.add_in_flight(in_flight.issue, "claude")
    write_running_task(env, running.issue)
    code, out, _err = run(["andon", "auto-answer", "--json"], capsys)
    assert code == 0
    assert [a["andon_id"] for a in json.loads(out)["answers"]] == [idle.id]


def test_andon_answer_reports_failed_resume_with_manual_hint(env, monkeypatch, capsys):
    _client, record = raise_andon_on(step="implement", kind="blocked")
    real_run = subprocess.run

    class FailingGhdag:
        CompletedProcess = subprocess.CompletedProcess

        @staticmethod
        def run(cmd, *args, **kwargs):
            if "ghdag" in " ".join(map(str, cmd)):
                return subprocess.CompletedProcess(cmd, 1)
            return real_run(cmd, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(subprocess, name)

    monkeypatch.setattr(resume_mod, "subprocess", FailingGhdag())
    code, _out, err = run(["andon", "answer", record.id, "resume_from_implement", "--by", "human"], capsys)
    assert code == ERROR_EXIT["FAILED"]
    assert_coded_error(err, "FAILED")
    assert "issuesmith resume" in err
    assert "--from implement" in err
