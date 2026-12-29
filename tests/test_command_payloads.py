"""Payload functions return what the matching CLI command prints, and never print."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from issuesmith import cli, engine
from issuesmith import queue as queue_mod
from issuesmith.cli_errors import fail, raise_failures
from issuesmith.config import get_config, reset_config_cache
from issuesmith.errors import IssuesmithError
from issuesmith.milestone import milestone_resume_payload, milestone_status_payload
from issuesmith.queue_store import QueueStore
from issuesmith.schemas import SCHEMA_NAMES


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "exec_jsonl": str(tmp_path / "jobs" / "exec.jsonl"),
            "done_dir": str(tmp_path / "jobs" / "done"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_config))
    reset_config_cache()
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    cfg = get_config()
    return SimpleNamespace(
        cfg=cfg,
        forge=queue_mod.get_forge(repo=cfg.repo),
        store=QueueStore(),
        phase=next(p for p in cfg.phases if p.writes_files).name,
        root=tmp_path,
    )


def run_cli(capsys, argv: list[str]) -> tuple[int, str, str]:
    capsys.readouterr()
    try:
        cli.main(argv)
        rc = 0
    except SystemExit as exc:
        rc = 0 if exc.code is None else int(exc.code)
    out = capsys.readouterr()
    return rc, out.out, out.err


def cli_json(capsys, argv: list[str]) -> Any:
    _rc, out, _err = run_cli(capsys, argv)
    return json.loads(out)


def silent(capsys, fn, *args, **kwargs):
    capsys.readouterr()
    result = fn(*args, **kwargs)
    assert capsys.readouterr().out == ""
    return result


def reset_queue(env) -> None:
    for name in ("queue.jsonl", "state.json"):
        (env.root / name).unlink(missing_ok=True)


def enqueue_kwargs(env, issue: int) -> dict[str, Any]:
    return dict(
        issue=issue,
        phase=env.phase,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by="tester",
    )


def enqueue_argv(env, issue: int) -> list[str]:
    return [
        "queue", "enqueue", "--issue", str(issue), "--phase", env.phase,
        "--source", "manual", "--actor-kind", "human", "--priority", "normal",
        "--requested-by", "tester",
    ]  # fmt: skip


def make_issue(env) -> int:
    return env.forge.issue_create("work", "body", labels=[])


def queued(env, issue: int) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=env.phase,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
    ).request_id


def halt_chain(env, parent: int) -> None:
    env.store.update_milestone_chain(parent, {"stage": "halted", "halted_reason": "boom"})


def error_of(exc: IssuesmithError) -> tuple[str, str, str | None]:
    return exc.code, exc.message, exc.hint


def cli_error(capsys, argv: list[str]) -> tuple[str, str, str | None]:
    rc, _out, err = run_cli(capsys, argv)
    assert rc != 0
    lines = err.splitlines()
    head = lines[0]
    code = head[len("error[") : head.index("]")]
    message = head[head.index("]: ") + 3 :]
    hint = lines[1][len("hint: ") :] if len(lines) > 1 else None
    return code, message, hint


def test_enqueue_matches_cli(env, capsys):
    issue = make_issue(env)
    payload = silent(capsys, queue_mod.enqueue_payload, **enqueue_kwargs(env, issue))
    reset_queue(env)
    printed = cli_json(capsys, enqueue_argv(env, issue))
    assert payload.pop("request_id") and printed.pop("request_id")
    assert payload == printed


def test_dequeue_matches_cli(env, capsys):
    issue = make_issue(env)
    rid = queued(env, issue)
    payload = silent(capsys, queue_mod.dequeue_payload, request_id=rid, reason="why")
    reset_queue(env)
    rid = queued(env, issue)
    argv = ["queue", "dequeue", "--request-id", rid, "--reason", "why"]
    assert {**payload, "request_id": rid} == cli_json(capsys, argv)


def test_dequeue_unknown_request_raises_cli_error(env, capsys):
    with pytest.raises(IssuesmithError) as info:
        queue_mod.dequeue_payload(request_id="nope")
    assert error_of(info.value) == cli_error(
        capsys, ["queue", "dequeue", "--request-id", "nope"]
    )


def test_release_matches_cli(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "codex", role="implementation", phase=env.phase)
    payload = silent(capsys, queue_mod.release_payload, issue=issue)
    env.store.add_in_flight(issue, "codex", role="implementation", phase=env.phase)
    cli_out = cli_json(capsys, ["queue", "release", "--issue", str(issue), "--json"])
    assert payload["issue"] == cli_out["issue"] == issue
    assert payload["role"] == cli_out["role"]


def test_release_without_in_flight_raises_cli_error(env, capsys):
    with pytest.raises(IssuesmithError) as info:
        queue_mod.release_payload(issue=99)
    assert error_of(info.value) == cli_error(
        capsys, ["queue", "release", "--issue", "99"]
    )


def test_unblock_payload_reports_removed(env, capsys):
    payload = silent(capsys, queue_mod.unblock_payload, kind="nothing", scope="nowhere")
    assert payload == {"removed": 0}
    rc, out, _ = run_cli(capsys, ["queue", "unblock", "--kind", "nothing", "--scope", "nowhere"])
    assert rc == 0 and "removed 0 block(s)" in out


def test_audit_matches_cli(env, capsys):
    queued(env, make_issue(env))
    payload = silent(capsys, queue_mod.audit_payload)
    assert payload == cli_json(capsys, ["queue", "audit", "--json"])


def test_doctor_matches_cli(env, capsys):
    payload = silent(capsys, queue_mod.doctor_payload)
    assert payload == cli_json(capsys, ["queue", "doctor", "--json"])


def test_doctor_forge_unavailable_raises(env, monkeypatch, capsys):
    def boom(**_kw):
        raise RuntimeError("no forge")

    monkeypatch.setattr(queue_mod, "get_forge", boom)
    with pytest.raises(IssuesmithError) as info:
        queue_mod.doctor_payload()
    assert info.value.code == "FAILED"
    assert capsys.readouterr().err == ""


def test_engine_show_matches_cli(env, capsys):
    assert silent(capsys, engine.show_payload) == cli_json(capsys, ["engine", "show", "--json"])


@pytest.mark.parametrize("errors", [[], ["bad model"]])
def test_engine_check_matches_cli(env, capsys, monkeypatch, errors):
    monkeypatch.setattr(engine, "check_state", lambda: list(errors))
    payload = silent(capsys, engine.check_payload)
    assert payload == {"ok": not errors, "errors": errors}
    assert payload == cli_json(capsys, ["engine", "check", "--json"])


def test_build_parser_alias():
    assert engine._build_parser is engine.build_parser


def test_milestone_status_matches_cli(env, capsys):
    parent = make_issue(env)
    payload = silent(capsys, milestone_status_payload, parent)
    assert payload == cli_json(capsys, ["milestone", "status", str(parent), "--json"])


def test_milestone_resume_halted_chain(env, capsys):
    parent = make_issue(env)
    halt_chain(env, parent)
    assert silent(capsys, milestone_resume_payload, parent) == {
        "parent": parent,
        "resumed": True,
    }


def test_milestone_resume_not_halted_raises_cli_error(env, capsys):
    parent = make_issue(env)
    with pytest.raises(IssuesmithError) as info:
        milestone_resume_payload(parent)
    assert error_of(info.value) == cli_error(capsys, ["milestone", "resume", str(parent)])


def test_andon_diagnose_matches_cli(env, capsys):
    payload = silent(capsys, cli.andon_diagnose_payload)
    assert payload == cli_json(capsys, ["andon", "diagnose", "--json"])


def test_labels_reconcile_matches_cli(env, capsys):
    make_issue(env)
    payload = silent(capsys, cli.labels_reconcile_payload)
    assert payload == cli_json(capsys, ["labels", "reconcile", "--json"])


def test_config_payloads_match_cli(env, capsys):
    assert silent(capsys, cli.config_show_payload) == cli_json(capsys, ["config", "show"])
    assert silent(capsys, cli.config_schema_payload) == cli_json(capsys, ["config", "schema"])
    for name in SCHEMA_NAMES:
        payload = silent(capsys, cli.config_schema_payload, name)
        assert payload == cli_json(capsys, ["config", "schema", name])


def test_raise_failures(capsys):
    with raise_failures():
        with pytest.raises(IssuesmithError) as info:
            fail("NOT_FOUND", "m", "h")
    assert error_of(info.value) == ("NOT_FOUND", "m", "h")
    assert fail("NOT_FOUND", "m", "h") == 1
    err = capsys.readouterr().err
    assert "error[NOT_FOUND]: m" in err and "hint: h" in err


def test_leaf_commands(env):
    leaves = cli.leaf_commands()
    for expected in [("queue", "enqueue"), ("engine", "resolve"), ("metrics", "rework"), ("gh",), ("resume",)]:
        assert expected in leaves
    assert ("queue",) not in leaves and ("engine",) not in leaves
    assert {leaf[0] for leaf in leaves} == set(cli._HANDLERS)
