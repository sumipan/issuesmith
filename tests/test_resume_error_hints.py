"""``resume`` failures print ``error[CODE]:`` and ``hint:``; successful output is unchanged."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from issuesmith.cli import main

_CONFIG = """\
repo: example/host
supported_repos: [example/host]
label_namespace: issuesmith
engines:
  implementation:
    heavy: [[cursor, auto]]
phases:
  - name: develop
    role: implementation
    entry_step: prepare
    handler: develop
    steps: [prepare, implement, verify]
steps:
  prepare: {module: issuesmith.lines.develop.prepare}
  implement: {module: issuesmith.lines.develop.implement}
  verify: {module: issuesmith.lines.develop.verify}
"""

ISSUE = 99


class _Forge:
    def issue_get(self, number, fields=None):
        return {"number": number, "state": "OPEN", "labels": [], "body": ""}

    def __getattr__(self, name):
        raise RuntimeError(f"forge.{name} is not faked")


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    from issuesmith.config import reset_config_cache

    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(_CONFIG)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
    reset_config_cache()
    monkeypatch.setattr("issuesmith.resume.get_forge", lambda *a, **k: _Forge())
    yield tmp_path
    reset_config_cache()


def _step(name, status="failed", *, uuid=None, depends=None):
    from ghdag.status import StepStatus

    return StepStatus(
        uuid=uuid or f"uuid-{name}",
        step_name=name,
        depends=depends or [],
        status=status,
        started_at=None,
        elapsed_sec=None,
        result_path=None,
        done_value=None,
        failure_class=None,
        cause=None,
        retry_policy=None,
        blocked_by=None,
    )


def _assert_error_then_hint(err: str, code: str | None = None) -> list[str]:
    lines = err.splitlines()
    idx = next(i for i, ln in enumerate(lines) if ln.startswith("error["))
    assert lines[idx + 1].startswith("hint:")
    if code:
        assert lines[idx].startswith(f"error[{code}]")
    return lines


@pytest.mark.parametrize("argv", [["--rebuild"], ["--from", "b1"]])
def test_cli_resume_without_record_prints_error_and_hint(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["resume", str(ISSUE), *argv])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert any(ln.startswith("error[") for ln in err.splitlines())
    assert any(ln.startswith("hint:") for ln in err.splitlines())


def test_upstream_blocker_has_error_hint_and_both_options(capsys):
    from issuesmith.resume import _validate_and_recover_from_step

    root = _step("implement", "failed", uuid="u-impl")
    review = _step("review", "pending", uuid="u-rev", depends=["u-impl"])
    rc = _validate_and_recover_from_step(
        ISSUE, "review", "develop", "issuesmith", [root, review], mark_done=None, force=False
    )
    assert rc == 1
    err = capsys.readouterr().err
    lines = _assert_error_then_hint(err, "FAILED")
    assert "upstream step(s) not succeeded" in err
    assert f"python3 -m issuesmith resume {ISSUE} --from implement" in err
    assert "--mark-done implement" in err
    assert any(ln.startswith("hint:") and "option 2" in ln for ln in lines)


def test_upstream_blocker_with_unrelated_mark_done(capsys):
    from issuesmith.resume import _validate_and_recover_from_step

    a = _step("a", "failed", uuid="u-a")
    b = _step("b", "failed", uuid="u-b", depends=["u-a"])
    c = _step("c", "pending", uuid="u-c", depends=["u-b"])
    rc = _validate_and_recover_from_step(
        ISSUE, "c", "develop", "issuesmith", [a, b, c], mark_done=["a"], force=False
    )
    assert rc == 1
    _assert_error_then_hint(capsys.readouterr().err, "FAILED")


def test_no_steps_without_exec_record(monkeypatch, capsys):
    from issuesmith.resume import _steps_accept_resume

    monkeypatch.setattr("issuesmith.resume._exec_step_handlers", lambda issue: [])
    assert _steps_accept_resume(ISSUE, "implement", "develop", []) is False
    err = capsys.readouterr().err
    _assert_error_then_hint(err, "NOT_FOUND")
    hint = next(ln for ln in err.splitlines() if ln.startswith("hint:"))
    assert f"ghdag trigger --issue {ISSUE} --handler develop --redispatch" in hint


def test_no_steps_in_wrong_handler(monkeypatch, capsys):
    from issuesmith.resume import _steps_accept_resume

    monkeypatch.setattr("issuesmith.resume._exec_step_handlers", lambda issue: [("other", "implement")])
    assert _steps_accept_resume(ISSUE, "implement", "develop", []) is False
    err = capsys.readouterr().err
    _assert_error_then_hint(err, "NOT_FOUND")
    hint = next(ln for ln in err.splitlines() if ln.startswith("hint:"))
    assert "--handler other" in hint


def test_dag_recover_unavailable(monkeypatch, capsys):
    from issuesmith.resume import resume

    monkeypatch.setattr("issuesmith.resume._catch_up_base_before_resume", lambda *a, **k: 0)
    monkeypatch.setattr("issuesmith.resume._generation_keys_available", lambda: False)
    assert resume(ISSUE, from_step="implement", handler="develop") == 1
    err = capsys.readouterr().err
    _assert_error_then_hint(err, "FAILED")
    assert "ghdag dag recover is not available" in err


def test_successful_mark_done_resume_keeps_progress_output(monkeypatch, capsys):
    from issuesmith import resume as mod

    root = _step("implement", "failed", uuid="u-impl")
    review = _step("review", "pending", uuid="u-rev", depends=["u-impl"])
    monkeypatch.setattr(mod, "_catch_up_base_before_resume", lambda *a, **k: 0)
    monkeypatch.setattr(mod, "_generation_keys_available", lambda: True)
    monkeypatch.setattr(mod, "_load_step_statuses", lambda *a, **k: [root, review])
    monkeypatch.setattr(mod, "_phase_for_handler", lambda handler: None)
    monkeypatch.setattr(mod, "_recover_and_restore", lambda *a, **k: 0)

    rc = mod.resume(ISSUE, from_step="review", handler="develop", mark_done=["implement"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "marked done: implement (u-impl)" in err
    assert not any(ln.startswith("error[") for ln in err.splitlines())


def test_successful_push_after_catch_up_keeps_progress_output(monkeypatch, capsys):
    from issuesmith import resume as mod

    def _git(worktree, *args):
        out = "new\n" if args[0] == "rev-parse" else ""
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod, "_git_in_worktree", _git)
    rc = mod._resume_push_after_catch_up(
        SimpleNamespace(), branch="feat/x", old_head="old", remote_head="old"
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "RESUME_PUSH: feat/x old..new" in err
    assert not any(ln.startswith("error[") for ln in err.splitlines())
