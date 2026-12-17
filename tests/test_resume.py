"""Tests for issuesmith.resume — central resume entry point (#3509)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from ghdag.status import StepStatus

from issuesmith.config import reset_config_cache
from issuesmith.queue_store import ResumePayload, in_flight_by_engine
from tests.conftest import NEXUS_DECLARATION_PHASES
from tests.test_queue_concurrency import (
    _VALID_BODY,
    _patch_paths,
    _store,
    _write_engine_state,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store_mock():
    store = MagicMock()
    store.remove_in_flight.return_value = None
    enqueue_result = MagicMock()
    enqueue_result.request_id = "req-123"
    enqueue_result.created = True
    store.enqueue.return_value = enqueue_result
    return store


def _one_failed_p1_step() -> list[StepStatus]:
    return [StepStatus("u-p1", "p1", [], "failed", None, None, None)]


def _impl_from_step_host(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/host",
                "label_namespace": "issuesmith",
                "timezone": "Asia/Tokyo",
                "supported_repos": ["example/host"],
                "paths": {
                    "queue": "jobs/issuesmith-queue.jsonl",
                    "queue_state": "logs/issuesmith-queue-state.json",
                    "queue_lock": "logs/issuesmith-queue.lock",
                    "seed": "configs/night-queue.yaml",
                    "night_state": "logs/night-queue-state.json",
                    "exec_jsonl": "jobs/exec.jsonl",
                    "done_dir": "jobs/done",
                    "quota_state": "jobs/quota-gate.json",
                    "metrics": "jobs/metrics.jsonl",
                    "worktrees_dir": ".claude/worktrees",
                    "external_dir": ".claude/external",
                    "workflow": "workflows/issuesmith.yml",
                    "template_dir": "workflows/issuesmith",
                    "engine_state": ".pipeline-state/issuesmith-engine.yml",
                },
                "engines": {
                    "design": {
                        "heavy": [["claude", "claude-sonnet-4-6"]],
                        "timeout_sec": 1800,
                    },
                    "implementation": {
                        "heavy": [["claude", "claude-sonnet-4-6"], ["cursor", "auto"]],
                        "timeout_sec": 3600,
                    },
                },
                "concurrency": {"default": 1, "per_engine": {"cursor": 1}},
                "phases": NEXUS_DECLARATION_PHASES,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    _patch_paths(tmp_path, monkeypatch, cfg_path)
    _write_engine_state(tmp_path, design="claude", implementation="cursor")
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / "done").mkdir(exist_ok=True)
    (jobs / "running").mkdir(exist_ok=True)
    (tmp_path / ".pipeline-state").mkdir(parents=True, exist_ok=True)


def _make_client_mock(labels=None):
    client = MagicMock()
    client.issue_get.return_value = {
        "labels": [{"name": lbl} for lbl in (labels or [])]
    }
    return client


# ---------------------------------------------------------------------------
# ValueError when no arguments
# ---------------------------------------------------------------------------

def test_resume_raises_without_args():
    from issuesmith.resume import resume
    with pytest.raises(ValueError, match="from_step"):
        resume(123)


# ---------------------------------------------------------------------------
# from_step path: in_flight release + ghdag recover
# ---------------------------------------------------------------------------


def test_resume_from_step_returns_1_when_ghdag_unavailable(capsys):
    from issuesmith.resume import resume
    with (
        patch("issuesmith.resume.QueueStore") as mock_store_cls,
        patch("issuesmith.resume._generation_keys_available", return_value=False),
    ):
        mock_store_cls.return_value = _make_store_mock()
        rc = resume(123, from_step="cp2")
    assert rc == 1
    captured = capsys.readouterr()
    assert "not available" in captured.err


# ---------------------------------------------------------------------------
# phase path: in_flight release + label reset + enqueue
# ---------------------------------------------------------------------------


def test_resume_phase_calls_apply_redispatch_labels():
    store = _make_store_mock()
    client = _make_client_mock(labels=["issuesmith:develop-running"])
    captured: list[tuple] = []

    def fake_labels(*args, **kwargs):
        captured.append(args)
        return None

    with (
        patch("issuesmith.resume.QueueStore", return_value=store),
        patch("issuesmith.resume.get_forge", return_value=client),
        patch("issuesmith.resume.get_config") as mock_cfg,
        patch("issuesmith.resume.apply_redispatch_labels", side_effect=fake_labels),
    ):
        mock_cfg.return_value.repo = "sumipan/issuesmith"
        from issuesmith.resume import resume
        resume(123, phase="develop")
    assert captured[0][1] == 123
    assert captured[0][2] == "develop"


def test_cmd_resume_both_flags_exits_2():
    """AC-3: --from and --phase together is argparse error, exits 2."""
    from issuesmith.cli import _cmd_resume
    with pytest.raises(SystemExit) as exc_info:
        _cmd_resume(["123", "--from", "cp2", "--phase", "develop"])
    assert exc_info.value.code == 2


def test_cmd_resume_no_flags_exits_2():
    """AC-4: neither --from nor --phase exits 2."""
    from issuesmith.cli import _cmd_resume
    with pytest.raises(SystemExit) as exc_info:
        _cmd_resume(["123"])
    assert exc_info.value.code == 2


def test_resume_phase_clears_in_flight_before_enqueue(tmp_path):
    """refs #7464: resume removes stale in_flight before phase redispatch."""
    from issuesmith.queue_store import QueueStore

    store = QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )
    store.add_in_flight(123, "claude", role="implementation", phase="develop")
    store.drop_stopped_issue(123, "stopped: andon wf:123:p1:0")
    client = _make_client_mock(labels=["issuesmith:develop-running"])

    with (
        patch("issuesmith.resume.QueueStore", return_value=store),
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume.get_forge", return_value=client),
        patch("issuesmith.resume.get_config") as mock_cfg,
        patch("issuesmith.resume.apply_redispatch_labels"),
    ):
        mock_cfg.return_value.repo = "sumipan/issuesmith"
        from issuesmith.resume import resume

        resume(123, phase="develop")

    snap = store.snapshot()
    assert snap.in_flight == []


def test_resume_starts_immediately_when_engine_slot_is_free(tmp_path, monkeypatch):
    """refs #8961: immediate from_step resume reserves cursor in_flight before recover."""
    _impl_from_step_host(tmp_path, monkeypatch)

    store = _store(tmp_path)
    recover_calls: list[tuple[int, str, str, bool]] = []
    in_flight_at_recover: list[list[dict]] = []

    def fake_recover(issue, handler, from_step, workflow, steps, *, force=False):
        del workflow, steps
        snap_now = store.snapshot()
        in_flight_at_recover.append(list(snap_now.in_flight))
        recover_calls.append((issue, handler, from_step, force))
        return 0

    with (
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume._generation_keys_available", return_value=True),
        patch("issuesmith.resume._load_step_statuses", return_value=_one_failed_p1_step()),
        patch("issuesmith.resume._recover_and_restore", side_effect=fake_recover),
        patch("issuesmith.resume._restore_running_state"),
        patch("issuesmith.resume.QueueStore", return_value=store),
        patch("issuesmith.resume.get_forge") as mock_forge,
    ):
        mock_forge.return_value.issue_get.return_value = {
            "body": _VALID_BODY,
            "number": 200,
        }
        from issuesmith.resume import resume

        rc = resume(200, from_step="p1", handler="impl", force=False)

    assert rc == 0
    assert recover_calls == [(200, "impl", "p1", False)]
    assert len(in_flight_at_recover) == 1
    cursor_count = in_flight_by_engine(in_flight_at_recover[0]).get("cursor", 0)
    assert cursor_count == 1
    assert any(e.get("issue") == 200 for e in in_flight_at_recover[0])
    assert store.snapshot().active_order == []


def test_from_step_without_exec_record_exits_1_without_recover(tmp_path, monkeypatch):
    """refs #10230: missing exec rows for the issue must not call ghdag recover."""
    _impl_from_step_host(tmp_path, monkeypatch)
    issue = 10230
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    exec_path.write_text(
        json.dumps(
            {
                "idempotency_key": "issuesmith:impl:99999",
                "annotations": {"step_name": "p1"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    store = _store(tmp_path)
    recover = MagicMock(return_value=0)

    with (
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume._generation_keys_available", return_value=True),
        patch("issuesmith.resume._run_ghdag_recover", recover),
        patch("issuesmith.resume._recover_and_restore", recover),
        patch("issuesmith.resume.QueueStore", return_value=store),
        patch("issuesmith.resume.get_forge") as mock_forge,
    ):
        mock_forge.return_value.issue_get.return_value = {"body": _VALID_BODY, "number": issue}
        from issuesmith.resume import resume

        rc = resume(issue, from_step="p1", handler="impl")

    assert rc == 1
    recover.assert_not_called()
    assert not any(e.get("issue") == issue for e in store.snapshot().in_flight)


def test_from_step_without_exec_record_is_not_queued_when_slot_full(
    tmp_path, monkeypatch, capsys,
):
    """refs #10230: no exec record must not enqueue a from_step resume when the engine is full."""
    _impl_from_step_host(tmp_path, monkeypatch)
    issue = 10231
    store = _store(tmp_path)
    store.add_in_flight(8903, "cursor", role="implementation", phase="develop")
    recover = MagicMock(return_value=0)

    with (
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume._generation_keys_available", return_value=True),
        patch("issuesmith.resume._run_ghdag_recover", recover),
        patch("issuesmith.resume._recover_and_restore", recover),
        patch("issuesmith.resume.QueueStore", return_value=store),
        patch("issuesmith.resume.get_forge") as mock_forge,
    ):
        mock_forge.return_value.issue_get.return_value = {"body": _VALID_BODY, "number": issue}
        from issuesmith.resume import resume

        rc = resume(issue, from_step="p1", handler="impl")

    assert rc == 1
    recover.assert_not_called()
    snap = store.snapshot()
    assert not any(
        (req := store.effective_request(snap, rid)) is not None and req.issue == issue
        for rid in snap.active_order
    )
    assert capsys.readouterr().out.strip() == ""


def test_from_step_without_exec_record_prints_redispatch_command(tmp_path, monkeypatch, capsys):
    """refs #10230: stderr guides redispatch when exec rows were cleaned up."""
    _impl_from_step_host(tmp_path, monkeypatch)
    issue = 10232

    with (
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume._generation_keys_available", return_value=True),
        patch("issuesmith.resume._run_ghdag_recover", MagicMock(return_value=0)),
        patch("issuesmith.resume.QueueStore") as mock_store_cls,
        patch("issuesmith.resume.get_forge") as mock_forge,
    ):
        mock_store_cls.return_value = _make_store_mock()
        mock_forge.return_value.issue_get.return_value = {"body": _VALID_BODY, "number": issue}
        from issuesmith.resume import resume

        rc = resume(issue, from_step="p1", handler="impl")

    assert rc == 1
    err = capsys.readouterr().err
    assert f"ghdag trigger --issue {issue} --handler impl --redispatch" in err
    assert "no exec.jsonl record" in err


def test_queued_resume_without_exec_record_returns_1(tmp_path, monkeypatch):
    """refs #10230: queued tick must fail closed when exec rows disappeared."""
    _impl_from_step_host(tmp_path, monkeypatch)
    issue = 10233
    payload = ResumePayload(
        from_step="p1",
        handler="impl",
        workflow="issuesmith",
        force=False,
    )
    recover = MagicMock(return_value=0)

    with (
        patch("issuesmith.resume._run_ghdag_recover", recover),
        patch("issuesmith.resume._recover_and_restore", recover),
    ):
        from issuesmith.resume import dispatch_queued_from_step_resume

        rc = dispatch_queued_from_step_resume(issue, payload)

    assert rc == 1
    recover.assert_not_called()


