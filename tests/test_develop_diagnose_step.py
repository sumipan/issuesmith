"""The develop line's diagnosis step: evidence collection, order run, outcome records."""
from __future__ import annotations

import json
import subprocess

import pytest

from issuesmith.andon import AndonRecord, list_open_records, note, raise_andon
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import StepContext
from issuesmith.diagnose import diagnoses_ledger_path
from issuesmith.engine import scripted_replies
from issuesmith.lines.develop.diagnose import run

BODY = "## Dependencies\n\nnone\n"
TEMPLATE = "diagnose.md"
UUID = "11111111-2222-3333-4444-555555555555"
OK = "\n```ghdag\nstatus: ok\ncode: DIAGNOSIS_DONE\n```\n"
GOOD = "```andon-diagnosis\nfix_kind: diagnose\nsummary: root cause found\nunknowns: [which host]\n```\n" + OK
STEP = StepConfig(module="issuesmith.lines.develop.diagnose", template=TEMPLATE)


@pytest.fixture
def forge(tmp_config, tmp_path, monkeypatch):
    from ghdag.forge import get_forge

    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    return get_forge()


@pytest.fixture
def cfg(forge):
    c = get_config()
    c.paths.template_dir.mkdir(parents=True, exist_ok=True)
    (c.paths.template_dir / TEMPLATE).write_text("input: ${diagnosis_input}\n")
    c.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    return c


def _ctx(issue, worktree="", **kw):
    return StepContext(
        issue_number=str(issue), base_branch="main", handler_name="diagnose",
        is_cross_repo="false", target_clone_path="", source="test",
        workflow_name="wf", worktree_path=str(worktree), **kw,
    )


def _andon(forge, tmp_path, issue, aid, request=True, raised=None, **kw):
    raise_andon(
        forge,
        AndonRecord(id=aid, kind="blocked", issue=issue, step="develop", summary="s", **kw),
        metrics_path=tmp_path / "metrics.jsonl",
    )
    if request:
        note(forge, aid, "diagnosis_requested", aid)


def _issue(forge, title="the title", body=BODY):
    return forge.issue_create(title, body)


def _record(forge, aid):
    return {r["id"]: r for r in list_open_records(forge)}[aid]


def _inputs(cfg):
    d = cfg.paths.done_dir.parent / "diagnose"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _the_input(cfg):
    (path,) = _inputs(cfg)
    return json.loads(path.read_text())


def _go(cfg, issue, reply=GOOD, step=STEP, worktree=""):
    with scripted_replies({f"{cfg.andon.diagnose.role}:{TEMPLATE}": reply}):
        return run(_ctx(issue, worktree), step)


def _comments(forge, n):
    return [c["body"] for c in forge.get_issue_comments(n)]


def _rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _git(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _done(result):
    assert result.status == "done" and result.markers == ["DIAGNOSIS_DONE"]


# --- 1. record choice ------------------------------------------------------


def test_picks_requested_andon_without_diagnosis(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "not-requested", request=False)
    _andon(forge, tmp_path, n, "done-already")
    note(forge, "done-already", "diagnosis", "diagnose")
    _andon(forge, tmp_path, n, "wanted")
    _done(_go(cfg, n))
    assert _the_input(cfg)["andon"]["id"] == "wanted"


def test_ignores_requested_andon_of_other_issue(forge, cfg, tmp_path):
    n, other = _issue(forge), _issue(forge)
    _andon(forge, tmp_path, other, "elsewhere")
    _done(_go(cfg, n))
    assert _inputs(cfg) == []


def test_note_naming_another_id_is_not_a_request(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1", request=False)
    note(forge, "a1", "diagnosis_requested", "other")
    _done(_go(cfg, n))
    assert _inputs(cfg) == []


def test_earliest_raised_wins(forge, cfg, tmp_path, monkeypatch):
    import issuesmith.lines.develop.diagnose as mod

    n = _issue(forge)
    _andon(forge, tmp_path, n, "b")
    _andon(forge, tmp_path, n, "a")
    stamps = {"b": "2030-01-02T00:00:00Z", "a": "2030-01-03T00:00:00Z"}
    real = mod.list_open_records
    monkeypatch.setattr(
        mod, "list_open_records",
        lambda c: [{**r, "raised_at": stamps[r["id"]]} for r in real(c)],
    )
    _done(_go(cfg, n))
    assert _the_input(cfg)["andon"]["id"] == "b"


def test_equal_raised_at_falls_back_to_id(forge, cfg, tmp_path, monkeypatch):
    import issuesmith.lines.develop.diagnose as mod

    n = _issue(forge)
    _andon(forge, tmp_path, n, "zz")
    _andon(forge, tmp_path, n, "aa")
    real = mod.list_open_records
    monkeypatch.setattr(
        mod, "list_open_records",
        lambda c: [{**r, "raised_at": "2030-01-01T00:00:00Z"} for r in real(c)],
    )
    _done(_go(cfg, n))
    assert _the_input(cfg)["andon"]["id"] == "aa"


# --- 2. early exits --------------------------------------------------------


def test_no_matching_andon_writes_no_input(forge, cfg):
    n = _issue(forge)
    _done(_go(cfg, n))
    assert _inputs(cfg) == []


@pytest.mark.parametrize(
    "issue,step,reason",
    [
        ("abc", STEP, "missing issue number"),
        ("1", None, "step config missing"),
        ("1", StepConfig(module="m"), "diagnose step has no template configured"),
    ],
    ids=["issue", "step", "template"],
)
def test_early_exit_reasons(forge, cfg, capsys, issue, step, reason):
    _done(run(_ctx(issue), step))
    assert reason in capsys.readouterr().err
    assert _inputs(cfg) == []


# --- 3/4. artifacts --------------------------------------------------------


def test_result_and_stderr_from_evidence(forge, cfg, tmp_path):
    jobs = cfg.paths.exec_jsonl.parent
    (jobs / "res.txt").write_text("r")
    (jobs / "err.txt").write_text("e")
    _rows(jobs / "audit.jsonl", [{"uuid": UUID, "stderr_path": "err.txt"}])
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1", evidence=f"result=res.txt uuid={UUID}")
    _done(_go(cfg, n))
    paths = _the_input(cfg)["paths"]
    assert paths["result_path"] == str((jobs / "res.txt").resolve())
    assert paths["stderr_path"] == str((jobs / "err.txt").resolve())
    assert paths["exec_jsonl"] == str(cfg.paths.exec_jsonl.resolve())


def test_result_from_newest_generation_of_this_issue(forge, cfg, tmp_path):
    jobs = cfg.paths.exec_jsonl.parent
    for name in ("old.txt", "new.txt", "foreign.txt", "other-step.txt"):
        (jobs / name).write_text(name)
    (jobs / "err.txt").write_text("e")
    _rows(jobs / "audit.jsonl", [
        {"uuid": "wrong", "stderr_path": "old.txt"},
        {"uuid": UUID, "stderr_path": "err.txt"},
    ])
    n = _issue(forge)
    wf = cfg.workflow_name()

    def row(key, step, result, uuid="x"):
        return {"idempotency_key": key, "annotations": {"step_name": step},
                "result_path": result, "uuid": uuid}

    _rows(cfg.paths.exec_jsonl, [
        row(f"{wf}:develop:{n}:1", "implement", "old.txt", "wrong"),
        row(f"{wf}:develop:{n}:2", "implement", "new.txt", UUID),
        row(f"{wf}:develop:{n}:2", "review", "other-step.txt"),
        row(f"{wf}:develop:{n + 50}:9", "implement", "foreign.txt"),
    ])
    _andon(forge, tmp_path, n, "a1", facts={"failed_step": "implement"})
    _done(_go(cfg, n))
    paths = _the_input(cfg)["paths"]
    assert paths["result_path"] == str((jobs / "new.txt").resolve())
    assert paths["stderr_path"] == str((jobs / "err.txt").resolve())


def test_older_generation_row_is_not_used(forge, cfg, tmp_path):
    jobs = cfg.paths.exec_jsonl.parent
    (jobs / "old.txt").write_text("old")
    (jobs / "err.txt").write_text("e")
    _rows(jobs / "audit.jsonl", [{"uuid": UUID, "stderr_path": "err.txt"}])
    n = _issue(forge)
    wf = cfg.workflow_name()

    def row(key, step, result, uuid="x"):
        return {"idempotency_key": key, "annotations": {"step_name": step},
                "result_path": result, "uuid": uuid}

    _rows(cfg.paths.exec_jsonl, [
        row(f"{wf}:develop:{n}:1", "implement", "old.txt", UUID),
        row(f"{wf}:develop:{n}:2", "review", "old.txt"),
    ])
    _andon(forge, tmp_path, n, "a1", facts={"failed_step": "implement"})
    _done(_go(cfg, n))
    paths = _the_input(cfg)["paths"]
    assert paths["result_path"] is None
    assert paths["stderr_path"] is None


def test_stderr_uses_matching_uuid_only(forge, cfg, tmp_path):
    jobs = cfg.paths.exec_jsonl.parent
    (jobs / "err.txt").write_text("e")
    _rows(jobs / "audit.jsonl", [{"uuid": "someone-else", "stderr_path": "err.txt"}])
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1", evidence=f"uuid={UUID}")
    _done(_go(cfg, n))
    assert _the_input(cfg)["paths"]["stderr_path"] is None


# --- 5/6. input file -------------------------------------------------------


def test_input_holds_issue_comments_and_worktree(forge, cfg, tmp_path):
    n = _issue(forge, title="Fix it", body=BODY + "details\n")
    forge.issue_update(n, labels_add=["bug"])
    forge.issue_comment(n, "plain human comment")
    _andon(forge, tmp_path, n, "a1")
    forge.issue_comment(n, "<!-- andon-answer -->\nanswer text")
    wt = _git(tmp_path / "wt")
    _done(_go(cfg, n, worktree=wt))
    data = _the_input(cfg)
    assert data["andon"]["id"] == "a1"
    assert data["issue"]["title"] == "Fix it"
    assert "details" in data["issue"]["body"]
    assert "bug" in data["issue"]["labels"]
    bodies = [c["body"] for c in data["issue"]["comments"]]
    assert "plain human comment" in bodies
    assert not any("andon-answer" in b or "```andon\n" in b for b in bodies)
    assert data["paths"]["worktree"] == str(wt.resolve())


def test_allowed_fix_kinds_add_diagnose(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1", facts={"trigger": "gate_error"})
    assert _record(forge, "a1")["fix_kinds"] == ["fix_line"]
    _done(_go(cfg, n))
    assert _the_input(cfg)["allowed_fix_kinds"] == ["fix_line", "diagnose"]


def test_allowed_fix_kinds_default_is_diagnose(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1")
    _done(_go(cfg, n))
    assert _the_input(cfg)["allowed_fix_kinds"] == ["diagnose"]


# --- 7. missing artifacts --------------------------------------------------


def test_missing_files_are_null_and_order_still_runs(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1", evidence=f"result=gone.txt uuid={UUID}")
    _done(_go(cfg, n, worktree="/no/such/dir"))
    paths = _the_input(cfg)["paths"]
    assert paths["worktree"] is None
    assert paths["result_path"] is None
    assert paths["stderr_path"] is None
    assert any("root cause found" in c for c in _comments(forge, n))


# --- 8. success ------------------------------------------------------------


def test_valid_proposal_is_stored(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1")
    _done(_go(cfg, n))
    assert _record(forge, "a1")["notes"]["diagnosis"] == "diagnose"
    comments = _comments(forge, n)
    assert any("```andon-diagnosis" in c and "root cause found" in c for c in comments)
    (row,) = [json.loads(x) for x in diagnoses_ledger_path(cfg.root).read_text().splitlines()]
    assert row["andon_id"] == "a1" and row["issue"] == n
    assert row["fix_kind"] == "diagnose" and row["summary"] == "root cause found"
    assert str(diagnoses_ledger_path(cfg.root)).startswith(str(tmp_path))


# --- 9. failure ------------------------------------------------------------


@pytest.mark.parametrize(
    "reply,reason",
    [
        ("no block here" + OK, "missing andon-diagnosis block"),
        ("```andon-diagnosis\nfix_kind: nope\nsummary: x\n```\n" + OK, "fix_kind not allowed"),
    ],
    ids=["no-block", "bad-kind"],
)
def test_bad_reply_records_failure(forge, cfg, tmp_path, reply, reason):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1")
    _done(_go(cfg, n, reply=reply))
    assert _record(forge, "a1")["notes"]["diagnosis"] == "failed"
    assert any(f"Diagnosis failed: {reason}" in c for c in _comments(forge, n))
    assert not diagnoses_ledger_path(cfg.root).exists()


def test_failed_engine_records_failure(forge, cfg, tmp_path):
    n = _issue(forge)
    _andon(forge, tmp_path, n, "a1")
    reply = "engine blew up\n```ghdag\nstatus: failed\ncode: DIAGNOSIS_FAILED\n```\n"
    _done(_go(cfg, n, reply=reply))
    assert _record(forge, "a1")["notes"]["diagnosis"] == "failed"
    assert any("Diagnosis failed: engine blew up" in c for c in _comments(forge, n))
    assert not diagnoses_ledger_path(cfg.root).exists()
