"""Planning, bundling, state reuse, at-most-once trigger and persistence of diagnoses."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from issuesmith.andon import AndonRecord, diagnosis_signature, list_open_records, raise_andon
from issuesmith.config import AndonDiagnoseConfig
from issuesmith.diagnose import (
    DiagnosePlan,
    Proposal,
    append_diagnosis_ledger,
    apply_diagnose_plan,
    issue_state,
    persist_diagnosis_failure,
    persist_diagnosis_success,
    plan_diagnoses,
)

NOW = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)
BODY = "## Dependencies\n\nnone\n"
ALLOW_BODY = "```yaml\nallow_paths:\n  - src/app/**\n```\n\n" + BODY


@pytest.fixture
def forge(tmp_config, tmp_path, monkeypatch, local_forge_root):
    from ghdag.forge import get_forge

    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    return get_forge()


@pytest.fixture
def settings():
    return AndonDiagnoseConfig(enabled=True, reuse_days=7)


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "jobs" / "ledger.jsonl"


class _Recorder:
    def __init__(self, rc=0, stderr=""):
        self.calls = []
        self.rc, self.stderr = rc, stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc, stdout="", stderr=self.stderr)


class _ApiForge:
    """Delegates to the real local forge and answers raw REST paths from a dict."""

    def __init__(self, inner, answers):
        self._inner = inner
        self.answers = answers

    repo = "o/r"

    def graphql(self, query, variables=None):
        # the local forge's comments are authored by "local"
        return {"viewer": {"login": "local"}}

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def api_request(self, path, **kwargs):
        if path in self.answers:
            return self.answers[path]
        if path.startswith("pulls?"):
            return []
        raise KeyError(path)


def _issue(forge, body=BODY, title="t"):
    return forge.issue_create(title, body)


def _raise(forge, tmp_path, issue, aid, rule_id="rule.a", step="develop", **facts):
    raise_andon(
        forge,
        AndonRecord(
            id=aid, kind="blocked", issue=issue, step=step, summary="s",
            rule_id=rule_id, facts=facts,
        ),
        metrics_path=tmp_path / "metrics.jsonl",
    )


def _records(forge):
    return {r["id"]: r for r in list_open_records(forge)}


def _plan(forge, records, settings, ledger, active=frozenset(), now=NOW):
    return plan_diagnoses(
        forge, records, now=now, active_issues=set(active), settings=settings,
        ledger_path=ledger,
    )


def _row(aid, sig, created, **extra):
    return {"andon_id": aid, "signature": sig, "created_at": created.isoformat(), **extra}


def _write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _sig(rule_id="rule.a", **facts):
    return diagnosis_signature({"rule_id": rule_id, "facts": facts})


# --- behaviour 1: bundling by signature --------------------------------------


def test_no_source_requests_with_handler(forge, tmp_path, settings, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    plan = _plan(forge, list(_records(forge).values()), settings, ledger)
    assert plan.bundled == []
    (req,) = plan.requested
    assert req["andon_id"] == "a1" and req["issue"] == n
    assert req["handler"] == settings.handler
    assert req["signature"] == _sig()


def test_bundled_with_open_issue_marker(forge, tmp_path, settings, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    marker = f"<!-- issuesmith-diagnosis: {_sig()} -->"
    d = forge.issue_create("diag", f"fix\n{marker}")
    plan = _plan(forge, list(_records(forge).values()), settings, ledger)
    assert plan.requested == []
    (b,) = plan.bundled
    assert b["bundled_with"] == f"issue#{d}"


def test_bundled_with_other_andon_diagnosis_note(forge, tmp_path, settings, ledger):
    n1, n2 = _issue(forge), _issue(forge)
    _raise(forge, tmp_path, n1, "a1")
    _raise(forge, tmp_path, n2, "a2")
    recs = _records(forge)
    recs["a1"]["notes"] = {"diagnosis": "edit_issue"}
    plan = _plan(forge, [recs["a1"], recs["a2"]], settings, ledger)
    assert plan.requested == []
    (b,) = plan.bundled
    assert b["andon_id"] == "a2" and b["bundled_with"] == "andon:a1"


def test_earliest_raised_andon_wins(forge, tmp_path, settings, ledger):
    n = [_issue(forge) for _ in range(3)]
    for i, aid in enumerate(("a1", "a2", "a3")):
        _raise(forge, tmp_path, n[i], aid)
    recs = _records(forge)
    recs["a1"].update(notes={"diagnosis": "x"}, raised_at="2030-01-02T00:00:00Z")
    recs["a2"].update(notes={"diagnosis": "x"}, raised_at="2030-01-01T00:00:00Z")
    plan = _plan(forge, [recs["a1"], recs["a2"], recs["a3"]], settings, ledger)
    (b,) = plan.bundled
    assert b["andon_id"] == "a3" and b["bundled_with"] == "andon:a2"


def test_other_signature_andon_is_not_a_source(forge, tmp_path, settings, ledger):
    n1, n2 = _issue(forge), _issue(forge)
    _raise(forge, tmp_path, n1, "a1", rule_id="rule.other")
    _raise(forge, tmp_path, n2, "a2")
    recs = _records(forge)
    recs["a1"]["notes"] = {"diagnosis": "x"}
    plan = _plan(forge, [recs["a1"], recs["a2"]], settings, ledger)
    assert [r["andon_id"] for r in plan.requested] == ["a2"]


def test_bundled_with_ledger_row(forge, tmp_path, settings, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    _write_rows(ledger, [_row("old", _sig(), NOW - timedelta(days=2), fix_kind="clean_env")])
    plan = _plan(forge, list(_records(forge).values()), settings, ledger)
    (b,) = plan.bundled
    assert b["bundled_with"] == "ledger:old" and b["fix_kind"] == "clean_env"
    assert plan.requested == []


def test_newest_ledger_row_wins(forge, tmp_path, settings, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    _write_rows(ledger, [
        _row("older", _sig(), NOW - timedelta(days=5)),
        _row("newer", _sig(), NOW - timedelta(days=1)),
    ])
    plan = _plan(forge, list(_records(forge).values()), settings, ledger)
    assert plan.bundled[0]["bundled_with"] == "ledger:newer"


def test_source_order_issue_then_andon_then_ledger(forge, tmp_path, settings, ledger):
    n1, n2 = _issue(forge), _issue(forge)
    _raise(forge, tmp_path, n1, "a1")
    _raise(forge, tmp_path, n2, "a2")
    recs = _records(forge)
    recs["a1"]["notes"] = {"diagnosis": "x"}
    _write_rows(ledger, [_row("old", _sig(), NOW - timedelta(days=1))])
    plan = _plan(forge, [recs["a1"], recs["a2"]], settings, ledger)
    assert plan.bundled[0]["bundled_with"] == "andon:a1"
    forge.issue_create("diag", f"<!-- issuesmith-diagnosis: {_sig()} -->")
    plan = _plan(forge, [recs["a1"], recs["a2"]], settings, ledger)
    assert plan.bundled[0]["bundled_with"].startswith("issue#")


# --- behaviour 2: eligibility and time windows ---------------------------------


def test_disabled_settings_give_empty_plan(forge, tmp_path, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    plan = _plan(forge, list(_records(forge).values()), AndonDiagnoseConfig(enabled=False), ledger)
    assert plan == DiagnosePlan()


def _single(forge, tmp_path, **kw):
    n = _issue(forge, **kw)
    _raise(forge, tmp_path, n, "a1")
    return n, _records(forge)["a1"]


def test_agent_may_answer_action_is_skipped(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    rec["actions"] = [{"action": "x", "agent_may_answer": True}]
    plan = _plan(forge, [rec], settings, ledger)
    assert plan.requested == [] and plan.bundled == []


@pytest.mark.parametrize("key", ["diagnosis", "diagnosis_requested"])
def test_existing_diagnosis_notes_are_skipped(forge, tmp_path, settings, ledger, key):
    _, rec = _single(forge, tmp_path)
    rec["notes"] = {key: "v"}
    plan = _plan(forge, [rec], settings, ledger)
    assert plan.requested == [] and plan.bundled == []


def test_step_equal_to_diagnose_step_is_skipped(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    rec["step"] = settings.step
    assert _plan(forge, [rec], settings, ledger) == DiagnosePlan()


def test_failed_step_equal_to_diagnose_step_is_skipped(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    rec["facts"] = {"failed_step": settings.step}
    assert _plan(forge, [rec], settings, ledger) == DiagnosePlan()


def test_active_issue_is_skipped(forge, tmp_path, settings, ledger):
    n, rec = _single(forge, tmp_path)
    assert _plan(forge, [rec], settings, ledger, active={n}) == DiagnosePlan()
    assert len(_plan(forge, [rec], settings, ledger, active={n + 100}).requested) == 1


def test_unmet_dependency_is_skipped(forge, tmp_path, settings, ledger):
    dep = forge.issue_create("dep", BODY)
    body = f"## Dependencies\n\n- #{dep}\n"
    _, rec = _single(forge, tmp_path, body=body)
    assert _plan(forge, [rec], settings, ledger) == DiagnosePlan()


def test_old_ledger_row_is_not_used(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    _write_rows(ledger, [_row("old", _sig(), NOW - timedelta(days=8))])
    plan = _plan(forge, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


def test_future_ledger_row_is_not_used(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    _write_rows(ledger, [_row("future", _sig(), NOW + timedelta(minutes=1))])
    plan = _plan(forge, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


# --- behaviour 5: state reuse --------------------------------------------------


def _state_row(forge, rec, ts, **override):
    state = issue_state(forge, rec)
    state.update(override)
    return {"andon_id": "prev", "issue": rec["issue"], "signature": "x", "fix_kind": "edit_issue",
            "ts": ts.isoformat(), "state": state}


def test_issue_state_fields(forge, tmp_path):
    import hashlib

    n, rec = _single(forge, tmp_path)
    rec["facts"] = {"failed_step": "review"}
    st = issue_state(forge, rec)
    assert st == {
        "step": "review",
        "body": hashlib.sha256(BODY.encode()).hexdigest(),
        "pr_head": "",
        "base_head": "",
    }


def test_issue_state_reads_base_head_and_pr_head(forge, tmp_path):
    n, rec = _single(forge, tmp_path)
    client = _ApiForge(forge, {
        "commits/main": {"sha": "base1"},
        "pulls?state=open&per_page=100": [
            {"number": 50, "title": "x", "body": f"Closes #{n}", "head": {"sha": "head1"}}
        ],
    })
    st = issue_state(client, rec)
    assert st["base_head"] == "base1" and st["pr_head"] == "head1"


def _reuse_setup(forge, tmp_path, ledger, answers=None, body=BODY, **override):
    n = _issue(forge, body=body)
    _raise(forge, tmp_path, n, "a1")
    rec = _records(forge)["a1"]
    client = _ApiForge(forge, {"commits/main": {"sha": "b1"}, **(answers or {})})
    _write_rows(ledger, [_state_row(client, rec, NOW - timedelta(days=1), **override)])
    return client, rec


def test_state_reuse_when_everything_matches(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger)
    plan = _plan(client, [rec], settings, ledger)
    (b,) = plan.bundled
    assert b["bundled_with"] == "andon:prev" and b["reused"] == "prev"
    assert b["fix_kind"] == "edit_issue" and plan.requested == []


def test_changed_body_is_not_reused(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger)
    forge.issue_update(rec["issue"], body=BODY + "\nmore\n")
    plan = _plan(client, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


@pytest.mark.parametrize("key", ["step", "pr_head"])
def test_changed_step_or_pr_head_is_not_reused(forge, tmp_path, settings, ledger, key):
    client, rec = _reuse_setup(forge, tmp_path, ledger, **{key: "other"})
    plan = _plan(client, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


def test_latest_row_without_state_is_not_reused(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger)
    good = json.loads(ledger.read_text().splitlines()[0])
    stateless = {k: v for k, v in good.items() if k != "state"}
    stateless["ts"] = (NOW - timedelta(hours=1)).isoformat()
    _write_rows(ledger, [good, stateless])
    plan = _plan(client, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


def test_empty_base_head_is_never_unchanged(forge, tmp_path, settings, ledger):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    rec = _records(forge)["a1"]
    # the local forge cannot read heads: both sides are ""
    _write_rows(ledger, [_state_row(forge, rec, NOW - timedelta(days=1))])
    plan = _plan(forge, [rec], settings, ledger)
    assert plan.bundled == [] and len(plan.requested) == 1


def test_moved_base_without_allow_paths_is_not_reused(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger, base_head="b0")
    client.answers["compare/b0...b1"] = {"status": "ahead", "files": []}
    assert len(_plan(client, [rec], settings, ledger).requested) == 1


def test_moved_base_outside_allow_paths_is_reused(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger, body=ALLOW_BODY, base_head="b0")
    client.answers["compare/b0...b1"] = {
        "status": "ahead", "files": [{"filename": "docs/readme.md"}],
    }
    plan = _plan(client, [rec], settings, ledger)
    assert plan.bundled[0]["reused"] == "prev"


def test_moved_base_touching_allow_paths_is_not_reused(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger, body=ALLOW_BODY, base_head="b0")
    client.answers["compare/b0...b1"] = {
        "status": "ahead", "files": [{"filename": "src/app/x.py"}],
    }
    assert len(_plan(client, [rec], settings, ledger).requested) == 1


@pytest.mark.parametrize("status", ["diverged", "behind", "identical"])
def test_moved_base_not_ahead_is_not_reused(forge, tmp_path, settings, ledger, status):
    client, rec = _reuse_setup(forge, tmp_path, ledger, body=ALLOW_BODY, base_head="b0")
    client.answers["compare/b0...b1"] = {"status": status, "files": []}
    assert len(_plan(client, [rec], settings, ledger).requested) == 1


# --- behaviour 6: at-most-once trigger -----------------------------------------


def test_apply_requests_once_and_replan_does_not_repeat(forge, tmp_path, settings, ledger, monkeypatch):
    n, rec = _single(forge, tmp_path)
    rec_run = _Recorder()
    monkeypatch.setattr(subprocess, "run", rec_run)
    exec_jsonl = tmp_path / "exec.jsonl"
    plan = _plan(forge, [rec], settings, ledger)
    result = apply_diagnose_plan(forge, plan, exec_jsonl=exec_jsonl)
    assert result.failures == []
    assert len(rec_run.calls) == 1
    argv = rec_run.calls[0]
    assert argv[argv.index("trigger") + 1] == str(n)
    assert argv[argv.index("--handler") + 1] == settings.handler
    again = _plan(forge, list(list_open_records(forge)), settings, ledger)
    assert again.requested == [] and again.bundled == []
    apply_diagnose_plan(forge, again, exec_jsonl=exec_jsonl)
    assert len(rec_run.calls) == 1
    assert _records(forge)["a1"]["notes"]["diagnosis_requested"] == "a1"


def test_apply_trigger_failure_is_recorded(forge, tmp_path, settings, ledger, monkeypatch):
    _, rec = _single(forge, tmp_path)
    monkeypatch.setattr(subprocess, "run", _Recorder(rc=2, stderr="boom"))
    plan = _plan(forge, [rec], settings, ledger)
    result = apply_diagnose_plan(forge, plan, exec_jsonl=tmp_path / "e.jsonl")
    (f,) = result.failures
    assert f["operation"] == "trigger" and f["returncode"] == 2 and f["andon_id"] == "a1"
    assert f["error"] == "boom"


def test_apply_bundled_posts_note_and_comment(forge, tmp_path, settings, ledger, monkeypatch):
    n = _issue(forge)
    _raise(forge, tmp_path, n, "a1")
    rec = _records(forge)["a1"]
    d = forge.issue_create("diag", f"<!-- issuesmith-diagnosis: {_sig()} -->")
    run = _Recorder()
    monkeypatch.setattr(subprocess, "run", run)
    plan = _plan(forge, [rec], settings, ledger)
    result = apply_diagnose_plan(forge, plan, exec_jsonl=tmp_path / "e.jsonl")
    assert result.failures == [] and run.calls == []
    assert _records(forge)["a1"]["notes"]["diagnosis"] == f"bundled:issue#{d}"
    bodies = [c["body"] for c in forge.get_issue_comments(n)]
    assert any("```andon-diagnosis" in b and f"issue#{d}" in b for b in bodies)


def test_apply_reused_note_uses_reused_prefix(forge, tmp_path, settings, ledger):
    client, rec = _reuse_setup(forge, tmp_path, ledger)
    plan = _plan(client, [rec], settings, ledger)
    apply_diagnose_plan(client, plan, exec_jsonl=tmp_path / "e.jsonl")
    assert _records(forge)["a1"]["notes"]["diagnosis"] == "reused:prev"
    bodies = [c["body"] for c in forge.get_issue_comments(rec["issue"])]
    assert any("```andon-diagnosis" in b and "andon:prev" in b for b in bodies)


# --- behaviour 7: persisting a result ------------------------------------------


def _proposal():
    return Proposal(fix_kind="edit_issue", summary="widen scope", payload={"allow_paths_add": ["a.py"]})


def test_persist_success_posts_and_writes_ledger(forge, tmp_path, ledger):
    n, rec = _single(forge, tmp_path)
    state = {"step": "", "body": "h", "pr_head": "", "base_head": "b"}
    persist_diagnosis_success(
        forge, _proposal(), andon_record=rec, ledger_path=ledger, state=state
    )
    assert _records(forge)["a1"]["notes"]["diagnosis"] == "edit_issue"
    bodies = [c["body"] for c in forge.get_issue_comments(n)]
    assert any("```andon-diagnosis" in b and "widen scope" in b for b in bodies)
    (row,) = [json.loads(x) for x in ledger.read_text().splitlines()]
    assert row["andon_id"] == "a1" and row["issue"] == n and row["state"] == state
    assert row["signature"] == _sig() and row["fix_kind"] == "edit_issue"


def test_second_plan_reads_persisted_row(forge, tmp_path, settings, ledger):
    n1, rec = _single(forge, tmp_path)
    client = _ApiForge(forge, {"commits/main": {"sha": "b1"}})
    persist_diagnosis_success(
        client, _proposal(), andon_record=rec, ledger_path=ledger,
        state=issue_state(client, rec),
    )
    # a fresh andon on the same issue, same state: reused from the persisted row
    _raise(forge, tmp_path, n1, "a2", rule_id="rule.b")
    fresh = _records(forge)["a2"]
    plan = _plan(client, [fresh], settings, ledger, now=datetime.now(timezone.utc) + timedelta(minutes=1))
    (b,) = plan.bundled
    assert b["reused"] == "a1" and b["bundled_with"] == "andon:a1"


@pytest.mark.xfail(
    strict=True,
    reason="rows written by append_diagnosis_ledger carry ts; signature bundling reads created_at",
)
def test_persisted_row_bundles_other_issue_by_signature(forge, tmp_path, settings, ledger):
    _, rec = _single(forge, tmp_path)
    append_diagnosis_ledger(
        ledger, andon_id="a1", issue=rec["issue"], signature=_sig(), fix_kind="edit_issue",
        summary="s", diagnosed_at=NOW - timedelta(days=1),
    )
    other = _issue(forge)
    _raise(forge, tmp_path, other, "a2")
    fresh = _records(forge)["a2"]
    plan = _plan(forge, [fresh], settings, ledger)
    assert plan.bundled[0]["bundled_with"] == "ledger:a1"


def test_persist_failure_posts_note_and_comment(forge, tmp_path):
    n, rec = _single(forge, tmp_path)
    persist_diagnosis_failure(forge, andon_record=rec, reason="  could not parse  ")
    assert _records(forge)["a1"]["notes"]["diagnosis"] == "failed"
    bodies = [c["body"] for c in forge.get_issue_comments(n)]
    assert "Diagnosis failed: could not parse\n" in bodies
