"""tools/call for the read-only tools that mirror CLI commands."""

from __future__ import annotations

import io
import json
import os
import sys
from types import SimpleNamespace

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import env as env_vars
from issuesmith.cli import main
from issuesmith.config import get_config, reset_config_cache
from issuesmith.mcp import serve


def rpc(method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message) + "\n"


def reply(method, params=None):
    out = io.StringIO()
    serve(io.StringIO(rpc(method, params)), out)
    return json.loads(out.getvalue())


def call(name, arguments):
    body = reply("tools/call", {"name": name, "arguments": arguments})
    result = body["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def cli_json(argv, capsys, stdin=None, monkeypatch=None):
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit):
        main(argv)
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    return tmp_config


NEW_TOOLS = [
    "issuesmith_deps_check",
    "issuesmith_tier",
    "issuesmith_comments",
    "issuesmith_doctor",
    "issuesmith_rehearse_check_steps",
]


def test_tools_list_includes_new_tools():
    names = {t["name"] for t in reply("tools/list")["result"]["tools"]}
    assert set(NEW_TOOLS) <= names


def test_deps_check_equals_cli(env, capsys):
    client = get_forge()
    heading = get_config().sections["dependencies"]
    dep = client.issue_create("dependency", "body")
    issue = client.issue_create("dependent", f"## {heading}\n\n- #{dep}\n")
    expected = cli_json(["deps", "check", str(issue)], capsys)
    is_error, got = call("issuesmith_deps_check", {"issue": issue})
    assert not is_error
    assert got == expected


def test_tier_design_doc_equals_cli(env, tmp_path, capsys):
    body = tmp_path / "body.md"
    body.write_text("## Background\n\ntext\n", encoding="utf-8")
    expected = cli_json(["tier", "design", "--body-file", str(body), "--json"], capsys)
    is_error, got = call("issuesmith_tier", {"step_id": "design", "body_file": str(body)})
    assert not is_error
    assert got == expected
    assert got["step_id"] == "design"


def test_tier_pr_diff_equals_cli(monkeypatch, capsys):
    from issuesmith.step_tier import main as tier_main

    tier = SimpleNamespace(kind="pr_diff", light_max_diff_lines=200)
    cfg = SimpleNamespace(steps={"review": SimpleNamespace(tier=tier)})
    monkeypatch.setattr("issuesmith.step_tier.get_config", lambda: cfg)
    argv = ["--diff-lines", "10", "--unchecked-ac", "0", "--gates-pass", "true", "--json"]
    assert tier_main("review", argv) == 0
    expected = json.loads(capsys.readouterr().out)
    args = {"step_id": "review", "diff_lines": 10, "unchecked_ac": 0, "gates_pass": True}
    is_error, got = call("issuesmith_tier", args)
    assert not is_error
    assert got == expected == {"step_id": "review", "tier": "light"}


def test_tier_wrong_inputs_are_tool_errors(env):
    is_error, got = call("issuesmith_tier", {"step_id": "design"})
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert got["error"]["hint"]


def test_comments_equals_cli(monkeypatch, capsys):
    comments = [{"body": "## B1 plan"}, {"body": "keep this"}]
    stdin = json.dumps({"body": "b", "comments": comments})
    expected = cli_json(["comments"], capsys, stdin, monkeypatch)
    is_error, got = call("issuesmith_comments", {"body": "b", "comments": comments})
    assert not is_error
    assert got == expected
    assert got["comments"] == [{"body": "keep this"}]


def test_comments_without_comments_is_empty_list():
    is_error, got = call("issuesmith_comments", {})
    assert not is_error
    assert got == {"comments": []}


def test_doctor_equals_cli_and_failure_is_not_an_error(env, capsys, monkeypatch):
    from issuesmith.ops import preflight

    def bad():
        return False, "forced: FAIL"

    bad.__name__ = "_check_forced"
    monkeypatch.setattr(preflight, "_PREFLIGHT_CHECKS", (bad,))
    expected = cli_json(["doctor", "--json"], capsys)
    is_error, got = call("issuesmith_doctor", {})
    assert not is_error
    assert got == expected
    assert got[0]["ok"] is False


@pytest.fixture
def rehearse_config(tmp_path, monkeypatch):
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "review.md").write_text("Review issue $issue_number\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    monkeypatch.setenv(env_vars.FORGE, "local")
    monkeypatch.setenv(env_vars.FORGE_ROOT, str(tmp_path / "unused-forge"))
    data = {
        "repo": "o/a",
        "supported_repos": ["o/a"],
        "phases": [
            {"name": "p", "role": "implementation", "entry_step": "work", "handler": "develop"}
        ],
        "paths": {"template_dir": str(templates)},
        "engines": {"review": {"heavy": [["claude", "claude-opus-5-5"]]}},
        "steps": {
            "work": {"module": "x.y"},
            "chk": {"module": "x.y", "check_of": "work", "requires": ["pr_scope"]},
        },
    }
    path = tmp_path / "rehearse.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv(env_vars.CONFIG, str(path))
    reset_config_cache()
    return str(path)


def test_rehearse_equals_cli(rehearse_config, capsys):
    expected = cli_json(["rehearse", "check-steps", "--config", rehearse_config, "--json"], capsys)
    is_error, got = call("issuesmith_rehearse_check_steps", {"config": rehearse_config})
    assert not is_error
    assert got == expected
    assert got["results"]


def test_rehearse_restores_environment_and_config(rehearse_config):
    before_env = dict(os.environ)
    before_cfg = get_config()
    is_error, _got = call("issuesmith_rehearse_check_steps", {"config": rehearse_config})
    assert not is_error
    assert dict(os.environ) == before_env
    assert get_config() == before_cfg


def test_rehearse_unmatched_scenario_is_a_normal_result(rehearse_config, monkeypatch):
    from issuesmith.ops import rehearse

    real = rehearse.rehearse_check_steps

    def unmatched(path):
        return tuple(
            r.__class__(**{**r.__dict__, "matched": False}) if hasattr(r, "__dict__") else r
            for r in real(path)
        )

    monkeypatch.setattr(rehearse, "rehearse_check_steps", unmatched)
    is_error, got = call("issuesmith_rehearse_check_steps", {"config": rehearse_config})
    assert not is_error
    assert got["results"] and not any(r["matched"] for r in got["results"])


@pytest.mark.parametrize("name,arg", [("issuesmith_deps_check", "issue"), ("issuesmith_tier", "step_id")])
def test_missing_required_argument(name, arg):
    body = reply("tools/call", {"name": name, "arguments": {}})
    assert body["error"] == {"code": -32602, "message": f"Invalid params: {arg} is required"}


@pytest.mark.parametrize("value", ["3", True, None])
def test_wrong_type_required_integer(value):
    body = reply("tools/call", {"name": "issuesmith_deps_check", "arguments": {"issue": value}})
    assert body["error"]["message"] == "Invalid params: issue is required"


@pytest.mark.parametrize(
    "name,args,arg,kind",
    [
        ("issuesmith_tier", {"step_id": "s", "diff_lines": "3"}, "diff_lines", "integer"),
        ("issuesmith_tier", {"step_id": "s", "gates_pass": "yes"}, "gates_pass", "boolean"),
        ("issuesmith_tier", {"step_id": "s", "body_file": 3}, "body_file", "string"),
        ("issuesmith_comments", {"comments": "x"}, "comments", "array"),
        ("issuesmith_comments", {"body": 3}, "body", "string"),
        ("issuesmith_rehearse_check_steps", {"config": 3}, "config", "string"),
    ],
)
def test_wrong_type_optional_argument(name, args, arg, kind):
    body = reply("tools/call", {"name": name, "arguments": args})
    assert body["error"] == {"code": -32602, "message": f"Invalid params: {arg} must be {kind}"}
