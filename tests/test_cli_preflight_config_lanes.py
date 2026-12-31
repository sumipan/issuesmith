"""CLI: gate-preflight, config, main-health and lanes check."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import get_config, reset_config_cache
from issuesmith.observe.main_health import LOG_FILENAME, state_path
from issuesmith.schemas import SCHEMA_NAMES, load_schema

NAMESPACE = "preflighttest"
FAILING_TEST_ID = "tests/test_sample.py::test_broken"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data["label_namespace"] = NAMESPACE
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


# --- gate-preflight -------------------------------------------------------


@pytest.fixture
def body_file(tmp_path):
    path = tmp_path / "body.md"
    path.write_text("no metadata block here\n", encoding="utf-8")
    return path


def test_gate_preflight_step_fails_on_violation(env, body_file, capsys):
    code, out, _err = run(["gate-preflight", "--step", "prepare", "--body-file", str(body_file)], capsys)
    payload = json.loads(out)
    assert code == 1
    assert payload["step"] == "prepare"
    assert {v["severity"] for v in payload["violations"]} == {"fail"}
    assert all(v["gate"] in get_config().steps["prepare"].requires for v in payload["violations"])
    assert payload["skipped"] == ["deps"]


def test_gate_preflight_step_passes_without_issue_gates(env, body_file, capsys):
    code, out, _err = run(["gate-preflight", "--step", "design", "--body-file", str(body_file)], capsys)
    assert code == 0
    assert json.loads(out) == {"step": "design", "violations": [], "skipped": ["deps"]}


def test_gate_preflight_step_reads_labels_file(env, body_file, tmp_path, capsys):
    labels = tmp_path / "labels.txt"
    labels.write_text("one\n\ntwo\n", encoding="utf-8")
    code, out, _err = run(
        ["gate-preflight", "--step", "design", "--body-file", str(body_file), "--labels-file", str(labels)],
        capsys,
    )
    assert code == 0
    assert json.loads(out)["step"] == "design"


def test_gate_preflight_gate_prints_violation_list(env, body_file, capsys):
    code, out, _err = run(["gate-preflight", "--gate", "design_lint", "--body-file", str(body_file)], capsys)
    violations = json.loads(out)
    assert code == 1
    assert violations
    assert all(v["severity"] == "fail" and v["rule_id"].startswith("design_lint") for v in violations)


def test_gate_preflight_unknown_step_is_invalid_value(env, body_file, capsys):
    code, _out, err = run(["gate-preflight", "--step", "nope", "--body-file", str(body_file)], capsys)
    assert code == ERROR_EXIT["INVALID_VALUE"]
    assert_coded_error(err, "INVALID_VALUE")
    assert "prepare" in err


def test_gate_preflight_unknown_gate_is_invalid_value(env, body_file, capsys):
    code, _out, err = run(["gate-preflight", "--gate", "nope", "--body-file", str(body_file)], capsys)
    assert code == ERROR_EXIT["INVALID_VALUE"]
    assert_coded_error(err, "INVALID_VALUE")
    assert "design_lint" in err


def test_gate_preflight_missing_files_are_not_found(env, body_file, tmp_path, capsys):
    missing = str(tmp_path / "absent.txt")
    code, _out, err = run(["gate-preflight", "--step", "design", "--body-file", missing], capsys)
    assert code == ERROR_EXIT["NOT_FOUND"]
    assert_coded_error(err, "NOT_FOUND")
    code, _out, err = run(
        ["gate-preflight", "--step", "design", "--body-file", str(body_file), "--labels-file", missing],
        capsys,
    )
    assert code == ERROR_EXIT["NOT_FOUND"]
    assert_coded_error(err, "NOT_FOUND")


# --- config ---------------------------------------------------------------


def test_config_show_prints_loaded_configuration(env, capsys):
    code, out, _err = run(["config", "show"], capsys)
    assert code == 0
    shown = json.loads(out)
    assert shown["label_namespace"] == NAMESPACE == get_config().label_namespace
    assert set(shown) == set(asdict(get_config()))


def test_config_schema_prints_the_packaged_schema(env, capsys):
    code, out, _err = run(["config", "schema"], capsys)
    assert code == 0
    assert json.loads(out) == load_schema("issuesmith-config")


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_config_schema_prints_each_named_schema(env, capsys, name):
    code, out, _err = run(["config", "schema", name], capsys)
    assert code == 0
    assert json.loads(out) == load_schema(name)


def test_config_schema_unknown_name_is_not_found(env, capsys):
    code, _out, err = run(["config", "schema", "no-such-schema"], capsys)
    assert code == ERROR_EXIT["NOT_FOUND"]
    assert_coded_error(err, "NOT_FOUND")
    assert "lanes-ledger" in err


def test_config_without_subcommand_is_a_missing_argument(env, capsys):
    code, _out, err = run(["config"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


def test_config_extract_line_unknown_line_is_invalid_value(env, tmp_path, capsys):
    code, _out, err = run(["config", "extract-line", "nope", str(tmp_path / "dest")], capsys)
    assert code == ERROR_EXIT["INVALID_VALUE"]
    assert_coded_error(err, "INVALID_VALUE")


# --- main-health ----------------------------------------------------------


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def main_health_repo(tmp_path, monkeypatch):
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    origin = tmp_path / "origin.git"
    worktree = tmp_path / "main-worktree"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(worktree)], check=True, capture_output=True)
    git(worktree, "checkout", "-q", "-B", "main")
    (worktree / "README").write_text("x\n")
    git(worktree, "add", "README")
    git(worktree, "commit", "-q", "-m", "init")
    git(worktree, "push", "-q", "origin", "main")
    return worktree


def health_command(exit_code, line):
    return [sys.executable, "-c", f"import sys; print({line!r}); sys.exit({exit_code})"]


def test_main_health_reports_red_with_failing_tests(env, main_health_repo, capsys):
    log_line = "ERROR    pkg.mod:mod.py:10 failure: job: CONTRACT_VIOLATION"
    command = health_command(1, f"{log_line}\nFAILED {FAILING_TEST_ID} - boom")
    configure(env, **{"observe.main_health": {"worktree": str(main_health_repo), "command": command}})
    code, out, _err = run(["main-health"], capsys)
    state = json.loads(state_path(get_config()).read_text())
    assert code == 0
    assert f"main_health: red {state['sha'][:12]}" in out
    assert f"  {FAILING_TEST_ID}" in out
    assert state["status"] == "red"
    assert state["failing"] == [FAILING_TEST_ID]


def test_main_health_reports_green(env, main_health_repo, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(0, "ok")}},
    )
    code, out, _err = run(["main-health"], capsys)
    state = json.loads(state_path(get_config()).read_text())
    assert code == 0
    assert f"main_health: green {state['sha'][:12]}" in out
    assert state["status"] == "green"


def test_main_health_shows_output_tail_when_red_without_test_ids(env, main_health_repo, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(3, "collection broke")}},
    )
    code, out, _err = run(["main-health"], capsys)
    assert code == 0
    assert "main_health: red" in out
    assert "  | collection broke" in out


def test_main_health_infrastructure_failure_leaves_no_state(env, tmp_path, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(tmp_path / "absent"), "command": health_command(0, "ok")}},
    )
    code, _out, err = run(["main-health"], capsys)
    assert code == ERROR_EXIT["FAILED"]
    assert "error[FAILED]" in err
    assert not state_path(get_config()).exists()


def counting_command(counter, exit_code):
    code = f"open({str(counter)!r}, 'a').write('x\\n'); import sys; sys.exit({exit_code})"
    return [sys.executable, "-c", code]


def test_main_health_same_commit_skips_command(env, main_health_repo, tmp_path, capsys):
    counter = tmp_path / "counter"
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": counting_command(counter, 1)}},
    )
    for _ in range(2):
        code, out, _err = run(["main-health"], capsys)
        assert code == 0
        assert "main_health: red" in out
        assert json.loads(state_path(get_config()).read_text())["status"] == "red"
    assert len(counter.read_text().splitlines()) == 1


def test_main_health_rerun_runs_again_on_same_commit(env, main_health_repo, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(1, "bad")}},
    )
    run(["main-health"], capsys)
    red_sha = json.loads(state_path(get_config()).read_text())["sha"]
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(0, "ok")}},
    )
    code, out, _err = run(["main-health", "--rerun"], capsys)
    state = json.loads(state_path(get_config()).read_text())
    assert code == 0
    assert f"main_health: green {red_sha[:12]}" in out
    assert state["status"] == "green"
    assert state["sha"] == red_sha
    assert "exit=0" in (state_path(get_config()).parent / LOG_FILENAME).read_text().splitlines()[0]


def test_main_health_rejects_unknown_argument(env, main_health_repo, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(0, "ok")}},
    )
    code, _out, err = run(["main-health", "--bogus"], capsys)
    assert code == 2
    assert err.startswith("error[UNKNOWN_ARGUMENT]: ")
    assert not state_path(get_config()).exists()


def test_main_health_is_disabled_without_configuration(env, capsys):
    code, out, _err = run(["main-health"], capsys)
    assert code == 0
    assert out.strip() == "main_health: disabled"


# --- lanes check ----------------------------------------------------------


def write_ledger(tmp_path, env_config, text):
    ledger = tmp_path / "lanes.yaml"
    ledger.write_text(text, encoding="utf-8")
    configure(env_config, **{"paths.lanes": str(ledger)})
    return ledger


def test_lanes_check_prints_the_plan(env, tmp_path, capsys):
    number = get_forge().issue_create("lane work", "body", labels=[f"{NAMESPACE}:ready"])
    write_ledger(tmp_path, env, f"lanes:\n  main: [{number}]\n")
    code, out, _err = run(["lanes", "check"], capsys)
    assert code == 0
    assert f"enqueue #{number} phase=" in out
    assert "lane=main" in out


def test_lanes_check_json_matches_the_report_file(env, tmp_path, capsys):
    number = get_forge().issue_create("lane work", "body")
    write_ledger(tmp_path, env, f"lanes:\n  main: [{number}]\nhold: []\n")
    report = tmp_path / "report.json"
    code, out, _err = run(["lanes", "check", "--json", "--out", str(report)], capsys)
    assert code == 0
    payload = json.loads(out)
    assert {"lane_status", "in_flight", "queued", "api_low", "generated_at"} <= set(payload)
    assert "main" in payload["lane_status"]
    assert json.loads(report.read_text()) == payload


def test_lanes_check_without_configured_ledger_is_a_config_error(env, capsys):
    code, _out, err = run(["lanes", "check"], capsys)
    assert code == ERROR_EXIT["CONFIG_ERROR"]
    assert_coded_error(err, "CONFIG_ERROR")
    assert "paths.lanes" in err


def test_lanes_check_json_config_error_is_json_on_stdout(env, capsys):
    code, out, err = run(["lanes", "check", "--json"], capsys)
    assert code == ERROR_EXIT["CONFIG_ERROR"]
    payload = json.loads(out)
    assert list(payload) == ["error"]
    assert payload["error"]["code"] == "CONFIG_ERROR"
    assert "paths.lanes" in payload["error"]["message"]
    assert "hint" in payload["error"]
    assert err == ""


# --- more paths ------------------------------------------------------------


def test_config_extract_line_writes_files_and_refuses_overwrite(env, tmp_path, capsys):
    dest = tmp_path / "extracted"
    code, out, _err = run(["config", "extract-line", "develop", str(dest)], capsys)
    written = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert code == 0
    assert written
    assert out.split() == written
    code, _out, err = run(["config", "extract-line", "develop", str(dest)], capsys)
    assert code == ERROR_EXIT["CONFLICT"]
    assert "error[CONFLICT]" in err


@pytest.mark.parametrize(
    "allow_paths", ["allow_paths:\n  - a.py\n  - b.py\n", "allow_paths: |\n  - a.py\n  - b.py\n"]
)
def test_gate_preflight_step_accepts_metadata_with_allow_paths(env, tmp_path, capsys, allow_paths):
    body = tmp_path / "meta.md"
    body.write_text(f"```yaml\nbase_branch: main\n{allow_paths}```\n\nbody\n", encoding="utf-8")
    code, out, _err = run(["gate-preflight", "--step", "prepare", "--body-file", str(body)], capsys)
    assert code in (0, 1)
    assert json.loads(out)["step"] == "prepare"


def test_lanes_without_subcommand_is_a_missing_argument(env, capsys):
    code, _out, err = run(["lanes"], capsys)
    assert code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert_coded_error(err, "MISSING_ARGUMENT")


def test_lanes_check_apply_enqueues_planned_issues(env, tmp_path, capsys):
    from issuesmith.queue_store import QueueStore

    number = get_forge().issue_create("lane work", "body", labels=[f"{NAMESPACE}:ready"])
    write_ledger(tmp_path, env, f"lanes:\n  main: [{number}]\n")
    code, out, _err = run(["lanes", "check", "--apply"], capsys)
    assert code == 0
    assert f"enqueue #{number}" in out
    assert [r.issue for r in QueueStore().snapshot().active_requests] == [number]


def test_lanes_check_payload_matches_the_json_output(env, tmp_path, capsys):
    from issuesmith.cli import lanes_check_payload

    number = get_forge().issue_create("lane work", "body")
    write_ledger(tmp_path, env, f"lanes:\n  main: [{number}]\n")
    code, out, _err = run(["lanes", "check", "--json"], capsys)
    payload = lanes_check_payload()
    shown = json.loads(out)
    assert code == 0
    assert payload["lane_status"] == shown["lane_status"]
    assert payload["queued"] == shown["queued"]


# --- --json ---------------------------------------------------------------


def _error(out):
    return json.loads(out)["error"]


def test_gate_preflight_json_matches_text_output(env, body_file, capsys):
    argv = ["gate-preflight", "--step", "prepare", "--body-file", str(body_file)]
    code, out, _err = run(argv, capsys)
    code_json, out_json, err_json = run([*argv, "--json"], capsys)
    assert (code_json, json.loads(out_json), err_json) == (code, json.loads(out), "")


def test_gate_preflight_json_errors(env, body_file, tmp_path, capsys):
    base = ["--body-file", str(body_file), "--json"]
    for argv, expected in (
        (["gate-preflight", "--step", "nope", *base], "INVALID_VALUE"),
        (["gate-preflight", "--gate", "nope", *base], "INVALID_VALUE"),
        (["gate-preflight", *base], "INVALID_VALUE"),
        (
            ["gate-preflight", "--step", "prepare", "--body-file", str(tmp_path / "absent"), "--json"],
            "NOT_FOUND",
        ),
    ):
        code, out, err = run(argv, capsys)
        assert err == ""
        assert _error(out)["code"] == expected
        assert code == ERROR_EXIT[expected]


def test_config_show_json_matches_text_output(env, capsys):
    code, out, _err = run(["config", "show"], capsys)
    code_json, out_json, err_json = run(["config", "show", "--json"], capsys)
    assert (code_json, out_json, err_json) == (code, out, "")


def test_config_schema_json_reports_unknown_argument_as_json(env, capsys):
    code, out, err = run(["config", "schema", "--json"], capsys)
    assert code == ERROR_EXIT["UNKNOWN_ARGUMENT"]
    assert err == ""
    assert _error(out)["code"] == "UNKNOWN_ARGUMENT"


def test_main_health_json_red_and_green(env, main_health_repo, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(1, f"FAILED {FAILING_TEST_ID} - boom")}},
    )
    code, out, err = run(["main-health", "--json"], capsys)
    state = json.loads(state_path(get_config()).read_text())
    payload = json.loads(out)
    assert (code, err) == (0, "")
    assert payload["status"] == "red"
    assert payload["sha"] == state["sha"] and len(payload["sha"]) > 12
    assert payload["failing"] == [FAILING_TEST_ID]
    assert set(payload) == {"status", "sha", "reason", "failing", "checked_at", "output_tail", "created_worktree"}
    configure(
        env,
        **{"observe.main_health": {"worktree": str(main_health_repo), "command": health_command(0, "ok")}},
    )
    code, out, _err = run(["main-health", "--json", "--rerun"], capsys)
    assert code == 0
    assert json.loads(out)["status"] == "green"


def test_main_health_json_disabled(env, capsys):
    code, out, _err = run(["main-health", "--json"], capsys)
    assert code == 0
    assert json.loads(out) == {"status": "disabled"}


def test_main_health_json_failure_and_bad_argument(env, tmp_path, capsys):
    configure(
        env,
        **{"observe.main_health": {"worktree": str(tmp_path / "absent"), "command": health_command(0, "ok")}},
    )
    code, out, err = run(["main-health", "--json"], capsys)
    assert (code, err) == (ERROR_EXIT["FAILED"], "")
    assert _error(out)["code"] == "FAILED" and _error(out)["hint"] is None
    code, out, err = run(["main-health", "--bogus", "--json"], capsys)
    assert (code, err) == (ERROR_EXIT["UNKNOWN_ARGUMENT"], "")
    assert set(_error(out)) == {"code", "message", "hint"}
