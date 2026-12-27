"""tools/call for the tools that change state: each is checked against the CLI."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import mcp
from issuesmith.andon import AndonRecord, raise_andon
from issuesmith.cli import main
from issuesmith.config import reset_config_cache
from issuesmith.mcp import serve
from issuesmith.queue_store import QueueBlock, QueueStore


def rpc(method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message) + "\n"


def raw_call(name, arguments):
    out = io.StringIO()
    serve(io.StringIO(rpc("tools/call", {"name": name, "arguments": arguments})), out)
    return json.loads(out.getvalue())


def call(name, arguments):
    result = raw_call(name, arguments)["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def run_cli(argv, capsys):
    try:
        code = main(argv)
    except SystemExit as exc:
        code = exc.code
    return code or 0, capsys.readouterr().out


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    queue_dir = tmp_path / "q"
    queue_dir.mkdir()
    (tmp_path / "forge").mkdir()
    data = yaml.safe_load(tmp_config.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(queue_dir / "queue.jsonl"),
            "queue_state": str(queue_dir / "state.json"),
            "queue_lock": str(queue_dir / "queue.lock"),
            "metrics": str(queue_dir / "metrics.jsonl"),
            "exec_jsonl": str(queue_dir / "exec.jsonl"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


_VOLATILE = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<id>"),
    (re.compile(r"\d{4}-\d\d-\d\d[T ][\d:.]+(?:[+-]\d\d:?\d\d|Z)?"), "<ts>"),
]


def _normal(text: str) -> str:
    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)
    return text


def observe(root: Path) -> dict:
    """Queue files and every issue's labels and comments, with ids and times masked."""
    seen: dict = {}
    for path in sorted((root / "q").glob("*")):
        if path.suffix != ".lock":
            seen[path.name] = _normal(path.read_text(encoding="utf-8"))
    client = get_forge()
    number = 1
    while True:
        try:
            issue = client.issue_get(number, fields=["number", "labels", "state"])
        except Exception:
            break
        labels = sorted(
            lab["name"] if isinstance(lab, dict) else str(lab) for lab in issue.get("labels") or []
        )
        bodies = [_normal(str(c.get("body"))) for c in client.get_issue_comments(number)]
        seen[f"issue-{number}"] = {"labels": labels, "state": issue.get("state"), "comments": bodies}
        number += 1
    return seen


def both_ways(root: Path, capsys, tool, arguments, argv):
    """Run the tool, restore the starting state, run the CLI, and compare the two end states."""
    snap = root / "snap"
    for name in ("q", "forge"):
        shutil.copytree(root / name, snap / name)
    is_error, result = call(tool, arguments)
    assert not is_error, result
    after_tool = observe(root)
    for name in ("q", "forge"):
        shutil.rmtree(root / name)
        shutil.copytree(snap / name, root / name)
    code, _out = run_cli(argv, capsys)
    assert code == 0
    after_cli = observe(root)
    assert after_tool == after_cli
    return result, after_tool


def new_issue(title="work item", body="body"):
    return get_forge().issue_create(title, body)


def enqueue(issue, phase="develop"):
    result = QueueStore().enqueue(
        issue=issue,
        phase=phase,
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["test"],
    )
    return result.request_id


def test_enqueue_equals_cli(env, capsys):
    issue = new_issue()
    args = {
        "issue": issue,
        "phase": "develop",
        "source": "s",
        "priority": "normal",
        "requested_by": "me",
    }
    argv = [
        "queue", "enqueue", "--issue", str(issue), "--phase", "develop", "--source", "s",
        "--actor-kind", "automation", "--priority", "normal", "--requested-by", "me",
    ]
    result, after = both_ways(env, capsys, "issuesmith_queue_enqueue", args, argv)
    assert result["created"] is True
    assert '"actor_kind": "automation"' in after["queue.jsonl"]


@pytest.mark.parametrize(
    ("override", "word"),
    [({"phase": "nosuchphase"}, "develop"), ({"priority": "urgent"}, "normal")],
)
def test_enqueue_invalid_value_changes_nothing(env, override, word):
    issue = new_issue()
    args = {
        "issue": issue,
        "phase": "develop",
        "source": "s",
        "priority": "normal",
        "requested_by": "me",
        **override,
    }
    before = observe(env)
    is_error, got = call("issuesmith_queue_enqueue", args)
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert word in got["error"]["hint"]
    assert observe(env) == before


def test_dequeue_equals_cli(env, capsys):
    issue = new_issue()
    request_id = enqueue(issue)
    result, _after = both_ways(
        env,
        capsys,
        "issuesmith_queue_dequeue",
        {"request_id": request_id, "reason": "not needed"},
        ["queue", "dequeue", "--request-id", request_id, "--reason", "not needed"],
    )
    assert result["outcome"] == "dequeued"


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_dequeue_blank_reason_is_invalid_value(env, reason):
    request_id = enqueue(new_issue())
    before = observe(env)
    is_error, got = call("issuesmith_queue_dequeue", {"request_id": request_id, "reason": reason})
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert observe(env) == before


def test_release_equals_cli(env, capsys):
    issue = new_issue()
    QueueStore().add_in_flight(issue, "claude", role="implementation")
    result, after = both_ways(
        env,
        capsys,
        "issuesmith_queue_release",
        {"issue": issue},
        ["queue", "release", "--issue", str(issue), "--json"],
    )
    assert result["issue"] == issue
    assert '"in_flight": []' in after["state.json"]


def _block(kind="manual", scope="all"):
    QueueStore().add_block(
        QueueBlock(scope=scope, kind=kind, reason="r", until=None, set_by="test")
    )


def test_unblock_equals_cli(env, capsys):
    _block()
    result, after = both_ways(
        env,
        capsys,
        "issuesmith_queue_unblock",
        {"kind": "manual"},
        ["queue", "unblock", "--kind", "manual"],
    )
    assert result == {"removed": 1}
    assert '"blocks": []' in after["state.json"]


def test_unblock_without_kind_and_scope_changes_nothing(env):
    _block()
    state = env / "q" / "state.json"
    before = state.read_bytes()
    for arguments in ({}, {"kind": "", "scope": ""}):
        is_error, got = call("issuesmith_queue_unblock", arguments)
        assert is_error
        assert got["error"]["code"] == "MISSING_ARGUMENT"
        assert state.read_bytes() == before


def test_audit_equals_cli_and_purges_orphans(env, capsys):
    store = QueueStore()
    with store.lock():
        state = store._load_state_unlocked()
        state["active_order"] = ["ghost-request"]
        store._save_state_unlocked(state)
    result, after = both_ways(
        env, capsys, "issuesmith_queue_audit", {}, ["queue", "audit", "--json"]
    )
    assert result == {"ok": True, "purged": ["ghost-request"], "errors": []}
    assert "ghost-request" not in after["state.json"]


def test_andon_diagnose_equals_cli(env, capsys):
    new_issue()
    result, _after = both_ways(
        env,
        capsys,
        "issuesmith_andon_diagnose",
        {"apply": True},
        ["andon", "diagnose", "--apply", "--json"],
    )
    assert set(result) == {"bundled", "requested", "failures"}


def test_labels_reconcile_equals_cli(env, capsys):
    issue = new_issue()
    enqueue(issue)
    result, after = both_ways(
        env,
        capsys,
        "issuesmith_labels_reconcile",
        {"fix": True},
        ["labels", "reconcile", "--fix", "--json"],
    )
    assert isinstance(result, list)


def test_milestone_resume_equals_cli(env, capsys):
    QueueStore().update_milestone_chain(
        7, {"stage": "halted", "stage_before_halt": "active", "halted_reason": "x"}
    )
    result, after = both_ways(
        env, capsys, "issuesmith_milestone_resume", {"parent": 7}, ["milestone", "resume", "7"]
    )
    assert result == {"parent": 7, "resumed": True}
    assert "halted" not in after["state.json"]


def test_milestone_resume_of_a_chain_that_is_not_halted_is_a_tool_error(env):
    is_error, got = call("issuesmith_milestone_resume", {"parent": 7})
    assert is_error
    assert got["error"]["code"] == "FAILED"


def test_resume_with_phase_equals_cli(env, capsys):
    issue = new_issue()
    result, after = both_ways(
        env,
        capsys,
        "issuesmith_resume",
        {"issue": issue, "phase": "develop"},
        ["resume", str(issue), "--phase", "develop"],
    )
    assert result["rc"] == 0
    assert result["result"]["created"] is True


@pytest.mark.parametrize("arguments", [{}, {"from_step": "review", "phase": "develop"}])
def test_resume_needs_exactly_one_of_from_step_and_phase(env, arguments):
    issue = new_issue()
    is_error, got = call("issuesmith_resume", {"issue": issue, **arguments})
    assert is_error
    assert got["error"]["code"] == "MISSING_ARGUMENT"


@pytest.mark.parametrize(
    ("tool", "target", "arguments"),
    [
        ("issuesmith_resume", "issuesmith.resume.resume_payload", {"issue": 1, "force": True}),
        ("issuesmith_resume", "issuesmith.resume.resume_payload", {"issue": 1, "rebuild": True}),
        (
            "issuesmith_queue_enqueue",
            "issuesmith.queue.enqueue_payload",
            {
                "issue": 1,
                "phase": "develop",
                "source": "s",
                "priority": "normal",
                "requested_by": "me",
                "force": True,
            },
        ),
    ],
)
def test_unknown_argument_is_invalid_params_and_nothing_runs(
    env, monkeypatch, tool, target, arguments
):
    def boom(*_a, **_k):
        raise AssertionError("payload function must not be called")

    monkeypatch.setattr(target, boom)
    name = next(k for k in ("force", "rebuild") if k in arguments)
    body = raw_call(tool, {"phase": "develop", **arguments} if tool == "issuesmith_resume" else arguments)
    assert body["error"]["code"] == -32602
    assert body["error"]["message"] == f"Invalid params: unknown argument {name}"


def _record(actions):
    return {"id": "issuesmith:1:review:0", "issue": 1, "actions": actions}


@pytest.fixture
def answers(monkeypatch):
    calls = []

    def fake_answer(client, andon_id, action, **kwargs):
        calls.append((andon_id, action, kwargs))

    monkeypatch.setattr("issuesmith.andon.answer", fake_answer)
    monkeypatch.setattr(
        "issuesmith.cli.andon_list_payload",
        lambda: [
            _record(
                [
                    {"action": "resume_from_review", "agent_may_answer": True},
                    {"action": "approve", "agent_may_answer": False},
                ]
            )
        ],
    )
    monkeypatch.setattr("ghdag.forge.get_forge", lambda **_k: object())
    return calls


def test_andon_answer_by_agent_when_allowed(env, answers):
    is_error, got = call(
        "issuesmith_andon_answer",
        {"andon_id": "issuesmith:1:review:0", "action": "resume_from_review"},
    )
    assert not is_error
    assert got == {"andon_id": "issuesmith:1:review:0", "action": "resume_from_review"}
    assert len(answers) == 1
    andon_id, action, kwargs = answers[0]
    assert (andon_id, action) == ("issuesmith:1:review:0", "resume_from_review")
    assert kwargs["answered_by"] == "agent"
    assert kwargs["via"] == "mcp"


def test_andon_answer_refused_when_agent_may_not(env, answers):
    is_error, got = call(
        "issuesmith_andon_answer", {"andon_id": "issuesmith:1:review:0", "action": "approve"}
    )
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert "resume_from_review" in got["error"]["hint"]
    assert answers == []


def test_andon_answer_hint_when_no_action_is_allowed(env, answers, monkeypatch):
    monkeypatch.setattr(
        "issuesmith.cli.andon_list_payload",
        lambda: [_record([{"action": "approve", "agent_may_answer": False}])],
    )
    is_error, got = call(
        "issuesmith_andon_answer", {"andon_id": "issuesmith:1:review:0", "action": "approve"}
    )
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert "issuesmith andon answer" in got["error"]["hint"]
    assert answers == []


def test_andon_answer_refuses_an_andon_without_issue(env, answers, monkeypatch):
    andon_id = "observe:0:main_red:0"
    QueueStore().set_observe_open_andons(
        [{"id": andon_id, "kind": "broken", "summary": "s", "evidence": ""}], now="t"
    )
    monkeypatch.setattr(
        "issuesmith.cli.andon_list_payload", lambda: [{"id": andon_id, "issue": 0, "actions": []}]
    )
    is_error, got = call("issuesmith_andon_answer", {"andon_id": andon_id, "action": "resume"})
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert "queue status" in got["error"]["hint"]
    assert answers == []


def test_andon_answer_keeps_the_andon_open_on_a_real_forge(env):
    client = get_forge()
    number = new_issue()
    andon = AndonRecord(
        id=f"issuesmith:{number}:review:0",
        kind="decision",
        issue=number,
        step="review",
        summary="needs a call",
        options=["approve", "reject"],
    )
    raise_andon(client, andon)
    before = observe(env)
    is_error, got = call("issuesmith_andon_answer", {"andon_id": andon.id, "action": "approve"})
    assert is_error
    assert got["error"]["code"] == "INVALID_VALUE"
    assert observe(env) == before


def test_andon_answer_of_an_unknown_andon_is_not_found(env):
    is_error, got = call("issuesmith_andon_answer", {"andon_id": "issuesmith:9:x:0", "action": "a"})
    assert is_error
    assert got["error"]["code"] == "NOT_FOUND"


def test_tool_output_stays_off_stdout(monkeypatch, capfd):
    def noisy(**_kwargs):
        print("x")
        subprocess.run([sys.executable, "-c", "print('y')"], check=True)
        return {"ok": True}

    monkeypatch.setattr(mcp, "_resolve_handler", lambda _handler: noisy)
    assert mcp._invoke_tool("issuesmith_queue_status", {}) == ({"ok": True}, False)
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "x" in captured.err and "y" in captured.err


def test_serve_writes_only_json_rpc_lines(monkeypatch, capfd):
    def noisy(**_kwargs):
        print("x")
        subprocess.run([sys.executable, "-c", "print('y')"], check=True)
        return {"ok": True}

    monkeypatch.setattr(mcp, "_resolve_handler", lambda _handler: noisy)
    requests = rpc("tools/list", msg_id=1) + rpc(
        "tools/call", {"name": "issuesmith_queue_status", "arguments": {}}, msg_id=2
    )
    serve(io.StringIO(requests), sys.stdout)
    sys.stdout.flush()
    lines = capfd.readouterr().out.splitlines()
    assert len(lines) == 2
    for line in lines:
        assert json.loads(line)["jsonrpc"] == "2.0"
