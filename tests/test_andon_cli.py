"""Tests for andon CLI subcommands and resume hook behavior (#3509)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_andon(
    *,
    andon_id: str = "issuesmith:42:cp2:0",
    kind: str = "decision",
    issue: int = 42,
    step: str = "cp2",
    summary: str = "test andon",
    rule_id: str = "cp2",
):
    from issuesmith.andon import Andon
    return Andon(
        id=andon_id,
        kind=kind,
        issue=issue,
        step=step,
        summary=summary,
        rule_id=rule_id,
    )


def _fake_client_with_andon(andon):
    from issuesmith.andon import to_comment
    client = MagicMock()
    comment_body = to_comment(andon)
    client.get_issue_comments.return_value = [{"body": comment_body, "id": 1}]
    client.list_issues.return_value = [{"number": andon.issue}]
    client.issue_comment.return_value = {}
    client.issue_update.return_value = {}
    return client


# ---------------------------------------------------------------------------
# andon CLI list
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _call_resume_hook: resume action → resume() called, dispatch_event not used
# ---------------------------------------------------------------------------

def test_call_resume_hook_handoff_no_dispatch_event():
    """handoff action must not call dispatch_event."""
    from issuesmith.andon import _call_resume_hook
    client = MagicMock()
    _call_resume_hook(client, "issuesmith:42:cp2:0", "handoff")
    client.dispatch_event.assert_not_called()


def test_call_resume_hook_bad_andon_id_graceful():
    """Malformed andon_id must not raise."""
    from issuesmith.andon import _call_resume_hook
    client = MagicMock()
    with patch("issuesmith.andon.resume") as mock_resume:
        _call_resume_hook(client, "bad-id", "resume")
    mock_resume.assert_not_called()


# ---------------------------------------------------------------------------
# dispatch_event must not be called anywhere in andon.py (§3509 AC)
# ---------------------------------------------------------------------------

def test_dispatch_event_not_called_on_answer():
    """answer() must not call dispatch_event after #3509."""
    a = _make_andon()
    client = _fake_client_with_andon(a)
    with (
        patch("issuesmith.andon._iter_open_andon_issues") as mock_iter,
        patch("issuesmith.andon._write_metrics"),
        patch("issuesmith.resume.resume", return_value=0),
    ):
        mock_iter.return_value = iter([{"number": a.issue}])
        from issuesmith.andon import answer
        answer(client, a.id, "resume")
    client.dispatch_event.assert_not_called()


# ---------------------------------------------------------------------------
# AC-5 / AC-6: andon list sort order and --all flag
# ---------------------------------------------------------------------------

def _make_andons_mixed():
    """Return a list of andons in an unsorted order for testing default sort."""
    from issuesmith.andon import Andon
    return [
        Andon(id="observe:1:orphan:uuid1:0", kind="blocked", issue=1, step="observe", summary="orphan"),
        Andon(id="issuesmith:2:cp2:0", kind="broken", issue=2, step="cp2", summary="broken thing"),
        Andon(id="observe:3:stall:develop:0", kind="blocked", issue=3, step="observe", summary="stall"),
        Andon(id="issuesmith:4:cp2:0", kind="decision", issue=4, step="cp2", summary="needs decision"),
        Andon(id="issuesmith:5:p2:0", kind="blocked", issue=5, step="p2", summary="blocked non-observe"),
    ]


def test_andon_list_default_sort_order():
    """AC-5: default list sorts decision → broken → non-observe blocked → observe blocked."""
    from io import StringIO
    from unittest.mock import MagicMock
    from unittest.mock import patch as mpatch

    from issuesmith.cli import _cmd_andon

    andons = _make_andons_mixed()
    fake_client = MagicMock()
    output = StringIO()

    with mpatch("issuesmith.andon.list_open", return_value=andons), \
         mpatch("ghdag.forge.get_forge", return_value=fake_client), \
         mpatch("sys.stdout", output):
        ret = _cmd_andon(["list"])

    assert ret == 0
    lines = [ln for ln in output.getvalue().splitlines() if ln.strip()]
    ids_in_output = [ln.split("\t")[0] for ln in lines]
    kinds_order = [ln.split("\t")[1] for ln in lines]
    steps_order = [next(a.step for a in andons if a.id == aid) for aid in ids_in_output]

    # decision must come first
    assert kinds_order[0] == "decision", f"expected decision first, got: {kinds_order}"
    # broken before non-observe blocked
    broken_idx = kinds_order.index("broken")
    non_obs_blocked_idx = next(
        i for i, (k, s) in enumerate(zip(kinds_order, steps_order))
        if k == "blocked" and s != "observe"
    )
    obs_blocked_indices = [
        i for i, (k, s) in enumerate(zip(kinds_order, steps_order))
        if k == "blocked" and s == "observe"
    ]
    assert broken_idx < non_obs_blocked_idx, "broken should precede non-observe blocked"
    assert all(i > non_obs_blocked_idx for i in obs_blocked_indices), (
        "observe blocked should come after non-observe blocked"
    )


def test_andon_list_all_flag_shows_unsorted():
    """AC-6: --all flag shows all andons without sorting (original order)."""
    from io import StringIO
    from unittest.mock import MagicMock
    from unittest.mock import patch as mpatch

    from issuesmith.cli import _cmd_andon

    andons = _make_andons_mixed()
    fake_client = MagicMock()
    output = StringIO()

    with mpatch("issuesmith.andon.list_open", return_value=andons), \
         mpatch("ghdag.forge.get_forge", return_value=fake_client), \
         mpatch("sys.stdout", output):
        ret = _cmd_andon(["list", "--all"])

    assert ret == 0
    lines = [ln for ln in output.getvalue().splitlines() if ln.strip()]
    ids_in_output = [ln.split("\t")[0] for ln in lines]
    ids_original = [a.id for a in andons]
    assert ids_in_output == ids_original, "--all should preserve original order"


# ---------------------------------------------------------------------------
# andon list --json / andon note (nexus #3678)
# ---------------------------------------------------------------------------

def _record(andon, *, raised_at: str = "2026-09-26T00:00:00Z", notes: dict | None = None) -> dict:
    from dataclasses import asdict
    return {**asdict(andon), "raised_at": raised_at, "notes": notes or {}}


def test_andon_list_json_all_keeps_order(capsys):
    import json

    from issuesmith.cli import _cmd_andon

    records = [_record(a) for a in _make_andons_mixed()]
    with patch("issuesmith.andon.list_open_records", return_value=records), \
         patch("ghdag.forge.get_forge", return_value=MagicMock()):
        ret = _cmd_andon(["list", "--all", "--json"])

    assert ret == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)] == [r["id"] for r in records]


def test_cli_answer_resume_nonzero_exits_1(capsys):
    """Refs #9577 AC3."""
    from issuesmith.cli import _cmd_andon

    andon = _make_andon(andon_id="issuesmith:42:p1:0", step="p1")
    client = _fake_client_with_andon(andon)
    with (
        patch("ghdag.forge.get_forge", return_value=client),
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon._write_metrics"),
        patch("issuesmith.andon.resume", return_value=1),
        patch(
            "issuesmith.andon._iter_open_andon_issues",
            return_value=iter([{"number": andon.issue}]),
        ),
    ):
        rc = _cmd_andon(["answer", andon.id, "resume_from_p1"])
    assert rc == 1
    out, err = capsys.readouterr()
    assert "answered" not in out
    assert "resume failed" in err


def test_cli_answer_resume_exception_exits_1(capsys):
    """Refs #9577 AC4."""
    from issuesmith.cli import _cmd_andon

    andon = _make_andon(andon_id="issuesmith:42:p1:0", step="p1")
    client = _fake_client_with_andon(andon)
    with (
        patch("ghdag.forge.get_forge", return_value=client),
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon._write_metrics"),
        patch("issuesmith.andon.resume", side_effect=RuntimeError("boom")),
        patch(
            "issuesmith.andon._iter_open_andon_issues",
            return_value=iter([{"number": andon.issue}]),
        ),
    ):
        rc = _cmd_andon(["answer", andon.id, "resume_from_p1"])
    assert rc == 1
    out, err = capsys.readouterr()
    assert "answered" not in out
    assert "RuntimeError: boom" in err


def test_cli_answer_resume_ok_prints_answered(capsys):
    """Refs #9577 AC5."""
    from issuesmith.cli import _cmd_andon

    andon = _make_andon(andon_id="issuesmith:42:p1:0", step="p1")
    client = _fake_client_with_andon(andon)
    with (
        patch("ghdag.forge.get_forge", return_value=client),
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon._write_metrics"),
        patch("issuesmith.andon.resume", return_value=0),
        patch(
            "issuesmith.andon._iter_open_andon_issues",
            return_value=iter([{"number": andon.issue}]),
        ),
    ):
        rc = _cmd_andon(["answer", andon.id, "resume_from_p1"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == f"answered {andon.id} with: resume_from_p1"


def test_cli_answer_by_agent_records_agent(tmp_path_factory):
    """Refs sumipan/nexus#6611."""
    from issuesmith.cli import _cmd_andon

    andon = _make_andon(andon_id="wf:42:cp2:0", issue=42)
    client = _fake_client_with_andon(andon)
    metrics = tmp_path_factory.getbasetemp() / "metrics.jsonl"
    with (
        patch("ghdag.forge.get_forge", return_value=client),
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon._call_resume_hook", return_value=None),
    ):
        assert _cmd_andon(["answer", andon.id, "handoff", "--by", "agent"]) == 0
    line = json.loads(metrics.read_text().strip().splitlines()[-1])
    assert line["answered_by"] == "agent"
    assert line["action"] == "handoff"


def test_andon_auto_answer_json_empty_rules(tmp_path, monkeypatch, capsys):
    import yaml

    from issuesmith.cli import _cmd_andon
    from issuesmith.config import reset_config_cache

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    with patch("ghdag.forge.get_forge", return_value=MagicMock(list_issues=lambda **k: [])):
        assert _cmd_andon(["auto-answer", "--json"]) == 0
    out = capsys.readouterr().out
    assert "answers" in out
    reset_config_cache()


def test_console_entry_runs_andon_list_json(monkeypatch, capsys):
    """AC-1 (#6697): cli.main runs andon list --json through the console entry table."""
    from issuesmith import cli

    records = [{"id": "a1", "kind": "decision", "issue": 1, "step": "cp2", "summary": "s"}]
    with patch("ghdag.forge.get_forge", return_value=MagicMock()), \
         patch("issuesmith.andon.list_open_records", return_value=records):
        with pytest.raises(SystemExit) as exc:
            cli.main(["andon", "list", "--json"])
        assert exc.value.code == 0
    out = capsys.readouterr().out
    assert json.loads(out) == records


# ---------------------------------------------------------------------------
# AC #8044: active issue detection for andon auto-answer
# ---------------------------------------------------------------------------


def _write_exec(exec_path, rows):
    exec_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


def _write_done(done_dir, uuid, content):
    (done_dir / uuid).write_text(content, encoding="utf-8")


def _write_running(running_dir, uuid):
    (running_dir / f"{uuid}.json").write_text("{}", encoding="utf-8")


def _auto_answer_cfg(tmp_path, monkeypatch):
    import yaml

    from issuesmith.config import reset_config_cache

    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    done_dir = tmp_path / "done"
    done_dir.mkdir()
    (tmp_path / "running").mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "sumipan/issuesmith",
                "paths": {"exec_jsonl": "exec.jsonl", "done_dir": "done"},
                "andon": {
                    "auto_answer": [
                        {
                            "name": "cp2_decision",
                            "match": {"rule_id": "cp2"},
                            "action": "resume",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(queue_dir))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    return queue_dir, done_dir


def test_active_issue_numbers_unions_queue_and_live_dags(tmp_path, monkeypatch):
    """Refs #8044 AC-1."""
    from issuesmith.cli import _active_issue_numbers
    from issuesmith.config import get_config, reset_config_cache
    from issuesmith.queue_store import QueueStore

    _, done_dir = _auto_answer_cfg(tmp_path, monkeypatch)
    store = QueueStore()
    store.enqueue(
        issue=41,
        phase="develop",
        source="test",
        actor_kind="automation",
        priority="normal",
        requested_by=["t"],
        requested_at="2026-09-26T00:00:00+00:00",
    )
    store.add_in_flight(42, "cursor", role="implementation")
    with store.lock():
        state = store._load_state_unlocked()
        state["in_flight"][0]["held"] = {"by": "wf:42:p1:0", "at": "2026-09-26T00:00:00+00:00"}
        store._save_state_unlocked(state)

    exec_path = tmp_path / "exec.jsonl"
    running_dir = tmp_path / "running"

    def _dag(issue, uuid, key):
        return {"uuid": uuid, "idempotency_key": key, "depends": []}

    rows = [
        _dag(43, "r43", "issuesmith:impl:43"),
        _dag(44, "p44a", "issuesmith:impl:44"),
        {"uuid": "p44b", "idempotency_key": "issuesmith:impl:44", "depends": ["p44a"]},
        _dag(45, "p45a", "issuesmith:impl:45"),
        {"uuid": "p45b", "idempotency_key": "issuesmith:impl:45", "depends": ["p45a"]},
        _dag(46, "p46a", "issuesmith:impl:46"),
        {"uuid": "p46b", "idempotency_key": "issuesmith:impl:46", "depends": ["p46a"]},
    ]
    _write_exec(exec_path, rows)
    _write_running(running_dir, "r43")
    _write_done(done_dir, "p44a", "0")
    _write_done(done_dir, "p45a", "0")
    _write_done(done_dir, "p45b", "DEFERRED")
    _write_done(done_dir, "p46a", "0")
    _write_done(done_dir, "p46b", "0")

    cfg = get_config()
    assert _active_issue_numbers(cfg) == {41, 42, 43, 44}
    reset_config_cache()


def test_auto_answer_skips_active_issue(tmp_path, monkeypatch, capsys):
    """Refs #8044 AC-2."""
    from issuesmith.cli import _cmd_andon
    from issuesmith.config import reset_config_cache
    from issuesmith.queue_store import QueueStore

    _auto_answer_cfg(tmp_path, monkeypatch)
    QueueStore().add_in_flight(42, "cursor", role="implementation")
    andon = _make_andon(andon_id="wf:42:cp2:0", issue=42)
    client = _fake_client_with_andon(andon)
    with patch("issuesmith.andon.list_open", return_value=[andon]), patch(
        "ghdag.forge.get_forge", return_value=client
    ):
        assert _cmd_andon(["auto-answer", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["answers"] == []
    assert plan["escalations"] == []
    with (
        patch("issuesmith.andon.list_open", return_value=[andon]),
        patch("ghdag.forge.get_forge", return_value=client),
        patch("issuesmith.andon.answer") as mock_answer,
    ):
        assert _cmd_andon(["auto-answer", "--apply"]) == 0
    mock_answer.assert_not_called()
    reset_config_cache()


def test_auto_answer_answers_idle_issue(tmp_path, monkeypatch, capsys):
    """Refs #8044 AC-3."""
    from issuesmith.cli import _cmd_andon
    from issuesmith.config import reset_config_cache

    _auto_answer_cfg(tmp_path, monkeypatch)
    andon = _make_andon(andon_id="wf:42:cp2:0", issue=42)
    client = _fake_client_with_andon(andon)
    with patch("issuesmith.andon.list_open", return_value=[andon]), patch(
        "ghdag.forge.get_forge", return_value=client
    ):
        assert _cmd_andon(["auto-answer", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["answers"]) == 1
    assert plan["answers"][0]["issue"] == 42
    assert plan["answers"][0]["rule"] == "cp2_decision"
    assert plan["answers"][0]["action"] == "resume"
    reset_config_cache()


def test_active_issue_numbers_treats_unavailable_sources_as_empty(tmp_path, monkeypatch):
    """Refs #8044 AC-4."""
    from issuesmith.cli import _active_issue_numbers
    from issuesmith.config import get_config, reset_config_cache
    from issuesmith.queue_store import QueueStore

    _auto_answer_cfg(tmp_path, monkeypatch)
    QueueStore().add_in_flight(7, "cursor")
    cfg = get_config()
    assert _active_issue_numbers(cfg) == {7}

    with patch("issuesmith.queue_store.QueueStore") as mock_store_cls:
        mock_store_cls.return_value.snapshot.side_effect = OSError("queue unreadable")
        assert _active_issue_numbers(cfg) == set()

    with patch(
        "issuesmith.observe.dag_state.load_dag_states",
        side_effect=OSError("dag unreadable"),
    ):
        assert _active_issue_numbers(cfg) == {7}

    with (
        patch("issuesmith.queue_store.QueueStore") as mock_store_cls,
        patch(
            "issuesmith.observe.dag_state.load_dag_states",
            side_effect=OSError("dag unreadable"),
        ),
    ):
        mock_store_cls.return_value.snapshot.side_effect = OSError("queue unreadable")
        assert _active_issue_numbers(cfg) == set()
    reset_config_cache()


@pytest.mark.parametrize("cmd", ["andon", "labels"])
def test_module_and_console_entry_agree(cmd, capsys):
    """AC-2 (#6697): -m issuesmith and cli.main share usage for andon and labels."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    src_path = str(repo_root / "src")
    env = {**os.environ, "PYTHONPATH": src_path}
    mod = subprocess.run(
        [sys.executable, "-m", "issuesmith", cmd],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc:
        cli.main([cmd])
    console_err = capsys.readouterr().err
    assert mod.returncode == 2
    assert exc.value.code == 2
    assert mod.stderr.strip() == console_err.strip()


def test_andon_diagnose_cli_dry_run_and_apply_json(tmp_path, monkeypatch):
    """Refs #8077 AC8."""
    import io
    import json as jsonlib
    import sys

    import yaml

    from issuesmith import cli
    from issuesmith.andon import Andon, list_open_records, raise_andon
    from issuesmith.config import reset_config_cache

    cfg_path = tmp_path / "issuesmith.yaml"
    exec_path = tmp_path / "exec.jsonl"
    exec_path.write_text("", encoding="utf-8")
    workflow_dir = tmp_path / "workflows" / "issuesmith"
    templates = workflow_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "diagnose.md").write_text("diagnose ${issue_number}\n", encoding="utf-8")
    (workflow_dir / "workflow.yml").write_text(
        """name: issuesmith
template_dir: templates
triggers:
  - label: diagnose-ready
    handler: diagnose
handlers:
  diagnose:
    steps:
      - id: diagnose
        template: diagnose
        model: claude-sonnet-4-6
""",
        encoding="utf-8",
    )
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/repo",
                "andon": {"diagnose": {"enabled": True}},
                "paths": {"exec_jsonl": str(exec_path)},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.chdir(tmp_path)
    reset_config_cache()

    from ghdag.forge import get_forge

    client = get_forge()
    number = client.issue_create("target", "body")
    andon = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="tests",
        facts={"failed_step": "p1", "trigger": "step", "rule_ids": ["repair.gave_up"]},
        options=[],
    )
    raise_andon(client, andon, metrics_path=tmp_path / "m.jsonl")
    before_comments = len(client.get_issue_comments(number))

    buf = io.StringIO()
    with patch.object(sys, "stdout", buf), patch(
        "ghdag.forge.get_forge", return_value=client
    ), patch("issuesmith.cli._active_issue_numbers", return_value=set()):
        with pytest.raises(SystemExit) as exc:
            cli.main(["andon", "diagnose", "--json"])
        assert exc.value.code == 0
    dry = jsonlib.loads(buf.getvalue())
    assert "bundled" in dry and "requested" in dry and "failures" in dry
    assert len(dry["requested"]) == 1
    assert len(client.get_issue_comments(number)) == before_comments
    assert exec_path.read_text(encoding="utf-8") == ""

    buf2 = io.StringIO()
    with patch.object(sys, "stdout", buf2), patch(
        "ghdag.forge.get_forge", return_value=client
    ), patch("issuesmith.cli._active_issue_numbers", return_value=set()):
        with pytest.raises(SystemExit) as exc:
            cli.main(["andon", "diagnose", "--json", "--apply"])
        assert exc.value.code == 0
    records = list_open_records(client)
    assert records[0]["notes"]["diagnosis_requested"] == andon.id
    assert len(client.get_issue_comments(number)) > before_comments
    rows = [jsonlib.loads(line) for line in exec_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1, buf2.getvalue()
    assert rows[0]["annotations"]["step_name"] == "diagnose"
    assert rows[0]["idempotency_key"].startswith(f"issuesmith:diagnose:{number}")
    audit_rows = [
        jsonlib.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    redispatch = [row for row in audit_rows if row.get("event_type") == "redispatch"]
    assert redispatch[0]["reason"] == f"diagnose {andon.id}"
    reset_config_cache()


def test_answer_records_via_and_job(tmp_path, monkeypatch):
    """Refs #10377 AC4."""
    import yaml
    from ghdag.forge import get_forge

    from issuesmith.andon import Andon, raise_andon
    from issuesmith.cli import _cmd_andon
    from issuesmith.config import get_config, reset_config_cache

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    client = get_forge()
    metrics = get_config().paths.metrics
    number = client.issue_create("via cli", "body")
    andon = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="via",
        incident="inc-1",
    )
    raise_andon(client, andon, metrics_path=metrics)
    with patch("issuesmith.andon._call_resume_hook", return_value=None):
        assert (
            _cmd_andon(
                [
                    "answer",
                    andon.id,
                    "resume",
                    "--by",
                    "agent",
                    "--via",
                    "patrol",
                    "--via-job",
                    "J",
                ]
            )
            == 0
        )
    answered = json.loads(metrics.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert answered["via"] == "patrol"
    assert answered["via_job"] == "J"
    assert answered["incident"] == "inc-1"

    andon2 = Andon(
        id=f"wf:{number}:p2:0",
        kind="blocked",
        issue=number,
        step="p2",
        summary="default via",
    )
    raise_andon(client, andon2, metrics_path=metrics)
    with patch("issuesmith.andon._call_resume_hook", return_value=None):
        assert _cmd_andon(["answer", andon2.id, "resume"]) == 0
    answered_lines = [
        json.loads(line)
        for line in metrics.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    answered_default = next(
        r for r in answered_lines if r.get("event") == "andon_answered" and r["andon_id"] == andon2.id
    )
    assert answered_default["via"] == "cli"
    assert "via_job" not in answered_default
    reset_config_cache()


def test_answer_rejects_invalid_via(tmp_path, monkeypatch, capsys):
    """Refs #10377 AC5."""
    import yaml
    from ghdag.forge import get_forge

    from issuesmith.andon import Andon, raise_andon
    from issuesmith.cli import _cmd_andon
    from issuesmith.config import get_config, reset_config_cache

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    client = get_forge()
    metrics = get_config().paths.metrics
    number = client.issue_create("invalid via", "body")
    andon = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="s",
    )
    raise_andon(client, andon, metrics_path=metrics)
    before = len(client.get_issue_comments(number))
    rc = _cmd_andon(["answer", andon.id, "resume", "--via", "Patrol!"])
    assert rc != 0
    _, err = capsys.readouterr()
    assert "INVALID_VALUE" in err
    assert len(client.get_issue_comments(number)) == before
    assert not any(
        json.loads(line).get("event") == "andon_answered"
        for line in metrics.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    reset_config_cache()
