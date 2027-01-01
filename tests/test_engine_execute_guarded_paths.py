"""Paths of ``issuesmith.engine`` that ``scripted_replies`` alone does not reach.

Covered: role/tier resolution and the ``engine=`` override, setup failure
(``require_setup`` on and off), the two-block reply contract, guarded transient
retries, the emit run, ``run_verified`` round limit, skip and recovery failure,
WIP-commit negative cases and the ``run`` / ``exec`` / ``switch`` / ``show``
actions of ``main``.

Not covered: ``main(["run-guarded", ...])`` ending in a retry signal. The signal
goes to ``handle_retry_signal``, which writes queue and forge state outside the
isolated test directory, so that case is left out.

Only process boundaries are faked: the forge is the local one under ``tmp_path``,
replies come from ``scripted_replies`` and the engine CLIs are ``sh`` stubs on
``PATH`` (each records its own name under ``tmp_path`` and exits 3).
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from ghdag.llm import ENGINE_SPECS
from ghdag.metrics import FailureClass
from ghdag.quota import QuotaGate

from issuesmith import engine
from issuesmith import env as env_mod
from issuesmith.config import reset_config_cache
from issuesmith.contract import RetryReason, RetrySignal

_PY = sys.executable
_FAILED = "STEP_FAILED"
_OK = "STEP_DONE"
_EMIT = "STEP_EMITTED"
_SKIP = "STEP_SKIPPED_EARLY"
_PATH = "".join(("P", "ATH"))
_FAIL_SCRIPT = "import sys; sys.exit(7)"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _make_repo(root: Path, checks: dict) -> Path:
    """Repository on ``main`` with a bare ``origin`` that already has the push."""
    origin = root / "origin.git"
    work = root / "target"
    work.mkdir()
    _git(root, "init", "-q", "--bare", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / ".issuesmith").mkdir()
    (work / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(checks))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    return work


def _block(status: str) -> str:
    """Reply block text for ``status``, built by the engine itself."""
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


def _paths(root: Path) -> dict[str, str]:
    return {
        "queue": str(root / "state" / "q.jsonl"),
        "queue_state": str(root / "state" / "s.json"),
        "queue_lock": str(root / "state" / "q.lock"),
        "metrics": str(root / "state" / "metrics.jsonl"),
        "quota_state": str(root / "state" / "quota.json"),
        "engine_state": str(root / "state" / "engine.yaml"),
        "worktrees_dir": str(root / "worktrees"),
    }


def _write_config(path: Path, root: Path) -> None:
    data = yaml.safe_load(path.read_text())
    data["paths"] = {**(data.get("paths") or {}), **_paths(root)}
    # Every role may use a second engine, so an engine switch or override exists.
    for role_cfg in data["engines"].values():
        present = {pair[0] for pair in role_cfg["heavy"]}
        if len(present) < 2:
            other = next(e for e in ("claude", "codex") if e not in present)
            role_cfg["heavy"].append([other, "alt-model"])
    path.write_text(yaml.safe_dump(data))


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    _write_config(tmp_config, tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for name in (
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_CALLER_STEP",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GHDAG_TASK_RECORDS",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _template(env: Path, name: str = "order.md") -> Path:
    path = env / name
    path.write_text("do the work for issue $issue_number\n")
    return path


def _stub_engines(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    bodies: dict[str, str] | None = None,
) -> Path:
    """``sh`` stubs named after every engine CLI; each logs its name, exits 3.

    ``bodies`` replaces the closing shell lines of the stub of one engine.
    """
    bindir = root / "bin"
    bindir.mkdir()
    log = root / "engine-calls.log"
    for name, spec in ENGINE_SPECS.items():
        stub = bindir / spec.cli
        tail = (bodies or {}).get(name, "exit 3")
        stub.write_text(f"#!/bin/sh\necho {name} >> '{log}'\n{tail}\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(_PATH, f"{bindir}{os.pathsep}{os.environ[_PATH]}")
    return log


def _calls(log: Path) -> list[str]:
    return log.read_text().split() if log.exists() else []


def _role_and_other_engine() -> tuple[str, str, str]:
    """A role, its current engine and another engine the role allows."""
    for role, allowed in engine.ROLE_ENGINES.items():
        current = engine.resolve(role).engine
        others = [e for e in allowed if e != current]
        if others:
            return role, current, others[0]
    raise AssertionError("no role with two engines")


# --- 1. resolution -------------------------------------------------------


def test_resolve_without_state_file_is_route_head_and_heavy_head(env):
    role = next(iter(engine.ROLE_ENGINES))

    assert not (env / "state" / "engine.yaml").exists()
    assert engine.resolve(role) == engine.route(role)[0]
    assert engine.resolve(role).engine == engine.HEAVY_ROUTES[role][0][0]


def test_resolve_follows_switch_to_another_allowed_engine(env):
    role, current, other = _role_and_other_engine()

    assert engine.switch_role(role, other, "chosen-model") == 0

    assert current != other
    assert engine.resolve(role) == engine.RoleSelection(other, "chosen-model")
    assert engine.route(role)[0] == engine.resolve(role)


def test_route_rejects_unknown_tier(env):
    role = next(iter(engine.ROLE_ENGINES))

    with pytest.raises(ValueError):
        engine.route(role, "bogus")
    with pytest.raises(ValueError):
        engine.resolve(role, "bogus")


def test_main_exec_rejects_unknown_engine_and_names_allowed(env, capsys):
    role = next(iter(engine.ROLE_ENGINES))
    order = _template(env)

    rc = engine.main(["exec", role, str(order), "--engine", "no-such"])

    assert rc != 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    for allowed in engine.ROLE_ENGINES[role]:
        assert allowed in text


def test_exec_file_engine_override_runs_other_engine_stub(env, monkeypatch):
    role, current, other = _role_and_other_engine()
    log = _stub_engines(env, monkeypatch)
    order = _template(env)

    rc = engine.exec_file(role, str(order), engine=other)

    assert rc != 0
    assert _calls(log) == [other]
    assert other != current


# --- 2. setup failure ----------------------------------------------------


def _setup_checks() -> dict:
    return {"setup": {"command": [_PY, "-c", _FAIL_SCRIPT]}}


def _guarded_output(env: Path, work: Path, reply: str | None = None, **kw):
    tpl = _template(env)
    replies = {} if reply is None else {f"review:{tpl.name}": reply}
    with engine.scripted_replies(replies):
        return engine.run_guarded_output(
            "review", str(tpl), ["issue_number=1"], [_OK], _FAILED,
            cwd=str(work), **kw,
        )


def test_setup_failure_returns_environment_error_without_engine(
    env, monkeypatch, capsys
):
    work = _make_repo(env, _setup_checks())
    log = _stub_engines(env, monkeypatch)

    rc, stdout = _guarded_output(env, work)

    assert rc == 1
    assert f"ENGINE_FAILURE: {FailureClass.ENGINE_ENVIRONMENT_ERROR.value}" in stdout
    assert _PY in capsys.readouterr().err
    assert _calls(log) == []


def test_setup_failure_is_not_overridden_by_commits_past_base(env, monkeypatch):
    work = _make_repo(env, _setup_checks())
    (work / "change.txt").write_text("change\n")
    _git(work, "add", "change.txt")
    _git(work, "commit", "-q", "-m", "work")
    _stub_engines(env, monkeypatch)

    run = engine.run_order(
        "review", "order", cwd=str(work), template="order.md"
    )

    assert run.returncode != 0
    assert run.failure_class == FailureClass.ENGINE_ENVIRONMENT_ERROR.value
    assert run.exit_overridden(work, "main") is False


def test_setup_failure_continues_when_setup_not_required(env, monkeypatch, capsys):
    work = _make_repo(env, _setup_checks())
    log = _stub_engines(env, monkeypatch)

    rc, stdout = _guarded_output(env, work, require_setup=False)

    assert rc == 1
    assert "continuing without setup" in capsys.readouterr().err
    assert _calls(log) == [engine.resolve("review").engine]
    assert FailureClass.ENGINE_ENVIRONMENT_ERROR.value not in stdout


# --- 3. guarded marker ---------------------------------------------------


def test_reply_with_malformed_second_block_violates_status_contract(env, capsys):
    # Only the last block counts, so a valid block followed by a broken one is
    # not a success.
    broken = "```ghdag\nstatus: ok\nno_such_key: 1\n```\n"

    rc, _stdout = _guarded_output(env, env, _block(_OK) + broken)

    assert rc == 1
    err = capsys.readouterr().err
    assert "status contract violated" in err
    assert engine.extract_status_values(err)[-1] == _FAILED


# --- 4. guarded transient ------------------------------------------------


def _run_empty(env: Path, tpl: Path, role: str = "review") -> int:
    with engine.scripted_replies({f"{role}:{tpl.name}": ""}):
        return engine.run_guarded(
            role, str(tpl), ["issue_number=1"], [_OK], _FAILED
        )


def _retries_file(env: Path) -> Path:
    return env / "state" / "engine-transient-retries.json"


def test_empty_reply_with_task_uuid_raises_transient_retry_then_fails(
    env, monkeypatch, capsys
):
    monkeypatch.setenv("GHDAG_TASK_UUID", "task-1")
    tpl = _template(env)

    with pytest.raises(RetrySignal) as caught:
        _run_empty(env, tpl)

    assert caught.value.reason is RetryReason.ENGINE_TRANSIENT
    snap = QuotaGate(state_path=env / "state" / "quota.json").snapshot()
    paused = snap.engines[engine.resolve("review").engine]
    assert paused.status == "paused"
    assert json.loads(_retries_file(env).read_text())

    rc = None
    for _ in range(50):
        try:
            rc = _run_empty(env, tpl)
        except RetrySignal:
            continue
        break

    assert rc == 1
    assert engine.extract_status_values(capsys.readouterr().out)[-1] == _FAILED
    assert json.loads(_retries_file(env).read_text()) == {}


def test_empty_reply_without_task_uuid_fails_without_retry(env, capsys):
    tpl = _template(env)

    assert _run_empty(env, tpl) == 1

    assert engine.extract_status_values(capsys.readouterr().out) == [_FAILED]
    assert not _retries_file(env).exists()


# --- 5. rounds -----------------------------------------------------------


class _Verified:
    def __init__(self, env: Path) -> None:
        self.main = env / "main.md"
        self.main.write_text("do the work\n")
        self.recover = env / "recover.md"
        self.recover.write_text("fix using $verify_report_filename\n")
        self.marker = env / "verify-ran"
        script = env / "verify.py"
        script.write_text(
            "import pathlib, sys\n"
            f"pathlib.Path({str(self.marker)!r}).write_text('x')\n"
            "sys.exit(int(sys.argv[1]))\n"
        )
        self.failing = f'"{_PY}" "{script}" 1'
        self.passing = f'"{_PY}" "{script}" 0'

    def run(self, verify: str, main_reply: str, **kw) -> int:
        with engine.scripted_replies({f"review:{self.main.name}": main_reply}):
            return engine.run_verified(
                "review", str(self.main), [], [_OK], _FAILED,
                verify, str(self.recover), **kw,
            )


def test_zero_max_loops_fails_without_recovery(env, monkeypatch, capsys):
    log = _stub_engines(env, monkeypatch)
    setup = _Verified(env)
    failures: list[engine.VerifiedFailure] = []

    rc = setup.run(
        setup.failing, _block(_OK), max_loops=0, on_failure=failures.append
    )

    assert rc == 1
    assert _calls(log) == []
    assert [f.kind for f in failures] == ["verify_failed"]
    assert engine.extract_status_values(capsys.readouterr().out) == [_FAILED]


def test_skip_status_prints_skipped_and_does_not_verify(env, capsys):
    setup = _Verified(env)

    # The skip marker is also an allowed success status of the main order.
    with engine.scripted_replies({f"review:{setup.main.name}": _block(_SKIP)}):
        rc = engine.run_verified(
            "review", str(setup.main), [], [_SKIP], _FAILED,
            setup.failing, str(setup.recover), skip_verify_statuses=[_SKIP],
        )

    assert rc == 0
    assert f"VERIFY: SKIPPED (status={_SKIP})" in capsys.readouterr().out
    assert not setup.marker.exists()


def test_recovery_process_failure_reports_exit_code(env, monkeypatch, capsys):
    log = _stub_engines(env, monkeypatch)
    setup = _Verified(env)
    failures: list[engine.VerifiedFailure] = []

    rc = setup.run(setup.failing, _block(_OK), on_failure=failures.append)

    assert rc == 1
    assert len(_calls(log)) == 1
    out = capsys.readouterr().out
    assert "REASON: recovery process exited with code" in out
    assert engine.extract_status_values(out) == [_FAILED]
    assert [f.kind for f in failures] == ["process_failed"]


# --- 6. emit run ---------------------------------------------------------


def test_emit_run_with_plain_reply_emits_one_ok_block(env, capsys):
    tpl = _template(env)

    with engine.scripted_replies({f"review:{tpl.name}": "all done, no block\n"}):
        rc = engine.run_guarded(
            "review", str(tpl), ["issue_number=1"], [_OK], _FAILED,
            emit_status=_EMIT,
        )

    out = capsys.readouterr().out
    assert rc == 0
    assert engine.extract_status_values(out) == [_EMIT]


def test_emit_run_with_reply_block_is_failure(env, capsys):
    tpl = _template(env)

    with engine.scripted_replies({f"review:{tpl.name}": _block(_OK)}):
        rc = engine.run_guarded(
            "review", str(tpl), ["issue_number=1"], [_OK], _FAILED,
            emit_status=_EMIT,
        )

    out = capsys.readouterr().out
    assert rc == 1
    assert engine.extract_status_values(out) == [_FAILED]
    assert "treated as failure" in out


def test_verified_emit_run_emits_status_after_verify_pass(env, capsys):
    setup = _Verified(env)

    rc = setup.run(setup.passing, "plain text\n", emit_status=_EMIT)

    out = capsys.readouterr().out
    assert rc == 0
    assert engine.extract_status_values(out) == [_EMIT]
    assert "VERIFY: PASS" in out


# --- 7. WIP negative cases -----------------------------------------------


def _in_worktree_config(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Config inside ``work`` so ``paths.*`` are runtime state of the worktree."""
    cfg = work / "issuesmith.yaml"
    cfg.write_text(Path(os.environ[env_mod.CONFIG]).read_text())
    _write_config(cfg, work)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "config")
    monkeypatch.setenv(env_mod.CONFIG, str(cfg))
    reset_config_cache()


def _implementation_fails(env: Path, work: Path) -> int:
    tpl = _template(env)
    return engine.run_guarded(
        "implementation", str(tpl), ["issue_number=1"], [_OK], _FAILED,
        cwd=str(work),
    )


def test_wip_commit_skipped_for_clean_worktree(env, monkeypatch):
    work = _make_repo(env, {})
    _stub_engines(env, monkeypatch)
    head = _git(work, "rev-parse", "HEAD")

    assert _implementation_fails(env, work) == 1

    assert _git(work, "rev-parse", "HEAD") == head


def test_wip_commit_skipped_when_only_runtime_state_changed(env, monkeypatch):
    work = _make_repo(env, {})
    _in_worktree_config(work, monkeypatch)
    _stub_engines(env, monkeypatch)
    (work / "state").mkdir(exist_ok=True)
    (work / "state" / "metrics.jsonl").write_text("{}\n")
    head = _git(work, "rev-parse", "HEAD")

    assert _implementation_fails(env, work) == 1

    assert _git(work, "rev-parse", "HEAD") == head


def test_wip_commit_skipped_outside_git_worktree(env, monkeypatch, capsys):
    plain = env / "plain"
    plain.mkdir()
    _stub_engines(env, monkeypatch)

    assert _implementation_fails(env, plain) == 1

    assert "wip commit skipped" in capsys.readouterr().err


def test_wip_commit_not_made_for_review_role(env, monkeypatch):
    work = _make_repo(env, {})
    _stub_engines(env, monkeypatch)
    (work / "feature.txt").write_text("half done\n")
    head = _git(work, "rev-parse", "HEAD")
    tpl = _template(env)

    rc = engine.run_guarded(
        "review", str(tpl), ["issue_number=1"], [_OK], _FAILED, cwd=str(work)
    )

    assert rc == 1
    assert _git(work, "rev-parse", "HEAD") == head
    assert (work / "feature.txt").exists()


# --- extra engine-process paths ------------------------------------------


def _pause(env: Path, name: str) -> None:
    now = datetime.now(timezone.utc)
    QuotaGate(state_path=env / "state" / "quota.json").report(
        engine=name, status="paused", observed_at=now,
        resume_at=now + timedelta(hours=1), reason="test",
    )


def test_rate_limited_engine_is_paused_and_route_falls_to_other_engine(
    env, monkeypatch
):
    role, current, other = _role_and_other_engine()
    log = _stub_engines(
        env, monkeypatch, {current: "echo 'HTTP 429 rate limit' >&2\nexit 1"}
    )
    order = _template(env)

    rc = engine.exec_file(role, str(order))

    assert rc != 0
    assert _calls(log) == [current, other]
    snap = QuotaGate(state_path=env / "state" / "quota.json").snapshot()
    assert snap.engines[current].status == "paused"


def test_rate_limit_with_no_other_engine_raises_retry_signal(env, monkeypatch):
    role, current, other = _role_and_other_engine()
    _stub_engines(
        env, monkeypatch, {current: "echo 'HTTP 429 rate limit' >&2\nexit 1"}
    )
    _pause(env, other)
    order = _template(env)

    with pytest.raises(RetrySignal) as caught:
        engine.exec_file(role, str(order))

    assert caught.value.reason is RetryReason.RATE_LIMITED


def test_engine_timeout_gives_exit_124(env, monkeypatch, capsys):
    role = "review"
    _stub_engines(
        env, monkeypatch, {n: "sleep 30" for n in ENGINE_SPECS}
    )
    state = engine._default_state()
    state[role]["timeout_sec"] = 2
    state_file = env / "state" / "engine.yaml"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(yaml.safe_dump(state))
    order = _template(env)

    rc = engine.exec_file(role, str(order))

    assert rc == 124
    assert "timed out" in capsys.readouterr().err


def test_reply_without_block_from_engine_is_retried_once(env, monkeypatch, capsys):
    # The engine answers in the stream format of its CLI, with no reply block.
    reply = json.dumps({"type": "result", "result": "no block here"})
    bodies = {engine.resolve("review").engine: f"echo '{reply}'"}
    log = _stub_engines(env, monkeypatch, bodies)
    tpl = _template(env)

    rc = engine.run_guarded(
        "review", str(tpl), ["issue_number=1"], [_OK], _FAILED
    )

    assert rc == 1
    assert "reply contract retry" in capsys.readouterr().err
    calls = _calls(log)
    assert len(calls) > 1
    assert len(set(calls)) == 1


# --- 8. main from argv ---------------------------------------------------


def test_main_switch_then_show_reports_state_file_source(env, capsys):
    role, _current, other = _role_and_other_engine()

    assert engine.main(["switch", role, other, "--model", "chosen-model"]) == 0
    capsys.readouterr()
    assert engine.main(["show", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert str(env / "state" / "engine.yaml") in payload["state_source"]
    shown = {r["role"]: r for r in payload["roles"]}
    assert shown[role]["engine"] == other
    assert shown[role]["model"] == "chosen-model"


def test_main_run_writes_scripted_reply_to_stdout(env, capsys):
    role = "review"
    tpl = _template(env)

    with engine.scripted_replies({f"{role}:{tpl.name}": "scripted text\n"}):
        rc = engine.main(["run", role, str(tpl), "issue_number=1"])

    assert rc == 0
    assert capsys.readouterr().out == "scripted text\n"


def test_main_exec_missing_file_is_rejected(env, capsys):
    rc = engine.main(["exec", "review", str(env / "missing.md")])

    assert rc == 1
    assert "REJECTED:" in capsys.readouterr().err


def test_main_run_verified_passes_with_scripted_reply(env, capsys):
    tpl = _template(env)
    recover = env / "recover.md"
    recover.write_text("fix\n")

    with engine.scripted_replies({f"review:{tpl.name}": _block(_OK)}):
        rc = engine.main(
            ["run-verified", "review", str(tpl), "--success", _OK,
             "--failure-status", _FAILED, "--verify", "true",
             "--recover", str(recover), "issue_number=1"]
        )

    assert rc == 0
    assert "VERIFY: PASS" in capsys.readouterr().out


# --- literal reading of problems items -----------------------------------

_FENCE = "```ghdag\nstatus: failed\ncode: REVIEW\nproblems:\n{}```\n"


def test_literal_reply_problems_is_idempotent_and_leaves_outside_text():
    raw = "intro - a #b\n" + _FENCE.format("  - x #y: it's\n") + "tail - z #w\n"

    first = engine._literal_reply_problems(raw)
    second = engine._literal_reply_problems(first.text)

    assert first.text != raw
    assert "  - 'x #y: it''s'\n" in first.text
    assert first.text.startswith("intro - a #b\n")
    assert first.text.endswith("tail - z #w\n")
    assert second.text == first.text
    assert first.unreadable is None


def test_literal_reply_problems_returns_input_without_fence():
    raw = "- plain #text\nno block\n"

    assert engine._literal_reply_problems(raw).text == raw


def test_literal_reply_problems_flags_continued_item():
    reply = engine._literal_reply_problems(_FENCE.format("  - a\n    b\n"))

    assert reply.unreadable is not None
    assert "continues on the next line" in reply.unreadable


def test_continued_item_triggers_reply_contract_retry(env, monkeypatch, capsys):
    block = _FENCE.format("  - first\n    second\n")
    reply = json.dumps({"type": "result", "result": block})
    bodies = {engine.resolve("review").engine: f"printf '%s\\n' '{reply}'"}
    log = _stub_engines(env, monkeypatch, bodies)
    tpl = _template(env)

    rc = engine.run_guarded("review", str(tpl), ["issue_number=1"], [_OK], _FAILED)

    assert rc == 1
    assert "reply contract retry" in capsys.readouterr().err
    assert len(_calls(log)) > 1


def test_retry_order_names_hash_and_colon():
    text = engine._render_reply_retry_order("x", "v", [_OK], _FAILED)

    assert '": "' in text
    assert '" #"' in text
