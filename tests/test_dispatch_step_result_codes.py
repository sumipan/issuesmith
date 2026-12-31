"""Exit codes and ``PIPELINE_STATUS`` output of ``map_step_result``, and the
retry path through ``main`` and ``handle_retry_signal``.

Only process boundaries are faked: the forge is the local one under ``tmp_path``
and the step is a small module written under ``tmp_path`` whose ``run`` returns
a fixed ``StepResult``.
"""

from __future__ import annotations

import textwrap
from datetime import datetime, timezone

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import from_comment
from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import (
    Andon,
    RetryReason,
    RetrySignal,
    StepResult,
    StepVerdict,
)
from issuesmith.engine import extract_status_values
from issuesmith.ops import dispatch

_STEP_ID = "probe"
_STEP_MODULE = "probe_pkg.runner"
_RETRY_STEP = textwrap.dedent(
    """\
    from datetime import datetime, timezone
    from issuesmith.contract import RetryReason, RetrySignal, StepResult

    def run(ctx):
        raise RetrySignal(
            reason=RetryReason.QUOTA_PAUSED,
            after=datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
            engines=("claude", "codex"),
        )
    """
)
_AFTER = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue" / "q.jsonl"),
        "queue_state": str(tmp_path / "queue" / "s.json"),
        "queue_lock": str(tmp_path / "queue" / "q.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "worktrees_dir": str(tmp_path / "worktrees"),
    }
    data["steps"] = {_STEP_ID: {"module": _STEP_MODULE, "requires": []}}
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {"module": "x.y"})
    tmp_config.write_text(yaml.safe_dump(data))
    pkg = tmp_path / "probe_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "runner.py").write_text(_RETRY_STEP, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(dispatch, "_STEP_MODULES", {_STEP_ID: _STEP_MODULE})
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _cfg():
    return get_config().steps[_STEP_ID]


def _map(result, issue, **kwargs):
    return dispatch.map_step_result(
        result,
        step_id=_STEP_ID,
        context={"issue_number": str(issue)},
        step_cfg=_cfg(),
        **kwargs,
    )


def _issue() -> int:
    return get_forge().issue_create("t", "body")


def _reply_lines(out: str) -> list[str]:
    """Lines inside the last fenced reply block, without the fences."""
    lines = out.splitlines()
    first = max(i for i, line in enumerate(lines) if line.startswith("```") and line != "```")
    end = lines.index("```", first + 1)
    return lines[first + 1 : end]


def test_done_with_one_marker_prints_marker_and_returns_zero(env, capsys):
    issue = _issue()
    result = StepResult(status="done", markers=["PROBE_DONE"])

    assert _map(result, issue) == 0

    out = capsys.readouterr().out
    assert extract_status_values(out) == ["PROBE_DONE"]
    assert "status: ok" in _reply_lines(out)


def test_done_with_several_markers_fails_with_dispatch_failed(env, capsys):
    issue = _issue()
    result = StepResult(status="done", markers=["PROBE_A", "PROBE_B"])

    assert _map(result, issue) == 1

    out = capsys.readouterr().out
    assert "PROBE_A" not in out and "PROBE_B" not in out
    assert "status: failed" in _reply_lines(out)
    assert extract_status_values(out) == ["DISPATCH_FAILED"]


def test_done_without_marker_returns_zero_and_prints_no_status(env, capsys):
    issue = _issue()

    assert _map(StepResult(status="done"), issue) == 0

    assert extract_status_values(capsys.readouterr().out) == []


def test_andon_result_raises_andon_on_issue_and_returns_one(env, capsys):
    issue = _issue()
    result = StepResult(
        status="andon",
        andon=Andon(
            kind="decision",
            rule_id="probe.rule",
            summary="needs a person",
            options=["split", "reject"],
        ),
    )

    assert _map(result, issue) == 1

    records = [
        r
        for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(issue))
        if r is not None
    ]
    assert len(records) == 1
    assert records[0].kind == "decision"
    assert records[0].step == _STEP_ID
    assert records[0].summary == "needs a person"
    assert records[0].rule_id == "probe.rule"
    assert records[0].options == ["split", "reject"]
    assert extract_status_values(capsys.readouterr().out) == []


def test_retry_result_raises_its_retry_signal(env):
    issue = _issue()
    signal = RetrySignal(reason=RetryReason.QUOTA_PAUSED, engines=("claude",))

    with pytest.raises(RetrySignal) as info:
        _map(StepResult(status="retry", retry=signal), issue)

    assert info.value is signal


def test_irreversible_step_with_failed_verdict_becomes_andon(env, capsys):
    issue = _issue()
    result = StepResult(status="done", markers=["PROBE_DONE"], irreversible=True)
    verdicts = [StepVerdict(passed=False, reason="gate failed")]

    assert _map(result, issue, verdicts=verdicts) == 1

    records = [
        from_comment(c["body"]) for c in get_forge().get_issue_comments(issue)
    ]
    records = [r for r in records if r is not None]
    assert [r.rule_id for r in records] == ["step.irreversible_gate_failed"]
    assert records[0].kind == "broken"
    assert extract_status_values(capsys.readouterr().out) == []


def test_non_step_result_is_rejected(env):
    with pytest.raises(TypeError):
        dispatch.map_step_result("done", step_id=_STEP_ID, context={}, step_cfg=_cfg())


def test_main_hands_retry_signal_back_as_quota_wait(env, capsys):
    issue = _issue()

    rc = dispatch.main([_STEP_ID, f"issue_number={issue}"])

    assert rc == 0
    lines = _reply_lines(capsys.readouterr().out)
    assert "status: wait_quota" in lines
    assert "engines: [claude, codex]" in lines
    assert f"after: {_AFTER.isoformat()}" in lines


def test_handle_retry_signal_without_engines_uses_role_engines(env, capsys):
    from issuesmith.engine import ROLE_ENGINES

    signal = RetrySignal(reason=RetryReason.QUOTA_PAUSED, role="design")
    expected = sorted(ROLE_ENGINES["design"])
    assert expected

    dispatch.handle_retry_signal(signal, _STEP_ID, None)

    lines = _reply_lines(capsys.readouterr().out)
    assert "status: wait_quota" in lines
    assert f"engines: [{', '.join(expected)}]" in lines
    assert not any(line.startswith("after:") for line in lines)


def test_handle_retry_signal_with_slot_cause_waits_for_slot(env, capsys):
    cause = sorted(dispatch._WAIT_SLOT_CAUSES)[0]
    signal = RetrySignal(
        reason=RetryReason.ENGINE_TRANSIENT, engines=("codex",), cause=cause
    )

    dispatch.handle_retry_signal(signal, _STEP_ID, None)

    lines = _reply_lines(capsys.readouterr().out)
    assert "status: wait_slot" in lines
    assert "engines: [codex]" in lines
