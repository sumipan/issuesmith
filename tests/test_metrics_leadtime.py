"""Lead-time metrics acceptance tests (#8614)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.metrics_leadtime import compute

REPO_ROOT = Path(__file__).resolve().parents[1]
_TZ = ZoneInfo("Asia/Tokyo")
_DONE_STEP = "m2"


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


def _write_config(
    tmp_path: Path,
    monkeypatch,
    *,
    metrics: Path | None = None,
    queue: Path | None = None,
) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    payload: dict = {
        "repo": "example/app",
        "timezone": "Asia/Tokyo",
        "phases": [{"name": "draft", "role": "design", "entry_step": "b1", "handler": "brushup"}],
        "metrics": {"done_step": _DONE_STEP},
    }
    if metrics is not None and queue is not None:
        payload["paths"] = {"metrics": str(metrics), "queue": str(queue)}
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _shell(
    *,
    uuid: str,
    issue: int,
    step: str,
    finished: str,
    wall_time_sec: int,
    status: str = "success",
) -> dict:
    return {
        "uuid": uuid,
        "engine": "shell",
        "status": status,
        "timestamp": finished,
        "step": step,
        "issue": str(issue),
        "wall_time_sec": wall_time_sec,
    }


def _step_started(*, parent: str, issue: int, step: str, ts: str) -> dict:
    return {
        "event": "step_started",
        "ts": ts,
        "parent_uuid": parent,
        "issue": issue,
        "step": step,
        "workflow": "impl",
    }


def _queue_row(*, issue: int, requested_at: str) -> dict:
    return {
        "issue": issue,
        "phase": "develop",
        "requested_at": requested_at,
        "priority": "normal",
        "requested_by": ["tester"],
    }


def _run_cli(
    *args: str,
    cwd: Path = REPO_ROOT,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT / "src")}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "issuesmith", "metrics", "leadtime", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )


def test_single_task_issue_leadtime_run_wait(tmp_path, monkeypatch):
    """AC1 (#8614)."""
    _write_config(tmp_path, monkeypatch)
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 9001
    _write_jsonl(
        queue,
        [_queue_row(issue=issue, requested_at="2026-12-01T10:00:00+09:00")],
    )
    parent = "u-done-9001"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T10:47:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T10:58:00+09:00",
                wall_time_sec=660,
            ),
        ],
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    row = result["issues"][0]
    assert row["leadtime_min"] == pytest.approx(58.0)
    assert row["run_min"] == pytest.approx(11.0)
    assert row["wait_min"] == pytest.approx(47.0)
    assert row["wait_ratio"] == pytest.approx(0.81)


def test_rerun_issue_counts_first_submission_to_last_done(tmp_path, monkeypatch):
    """AC2 (#8614)."""
    _write_config(tmp_path, monkeypatch)
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 9002
    _write_jsonl(
        queue,
        [
            _queue_row(issue=issue, requested_at="2026-12-01T10:00:00+09:00"),
            _queue_row(issue=issue, requested_at="2026-12-01T11:00:00+09:00"),
        ],
    )
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent="u-p1-a",
                issue=issue,
                step="p1",
                ts="2026-12-01T10:10:00+09:00",
            ),
            _shell(
                uuid="u-p1-a",
                issue=issue,
                step="p1",
                finished="2026-12-01T10:20:00+09:00",
                wall_time_sec=600,
                status="failed",
            ),
            _step_started(
                parent="u-p1-b",
                issue=issue,
                step="p1",
                ts="2026-12-01T11:05:00+09:00",
            ),
            _shell(
                uuid="u-p1-b",
                issue=issue,
                step="p1",
                finished="2026-12-01T11:15:00+09:00",
                wall_time_sec=600,
            ),
            _step_started(
                parent="u-done",
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T11:20:00+09:00",
            ),
            _shell(
                uuid="u-done",
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T11:30:00+09:00",
                wall_time_sec=600,
            ),
        ],
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    assert len(result["issues"]) == 1
    row = result["issues"][0]
    assert row["leadtime_min"] == pytest.approx(90.0)
    assert row["run_min"] == pytest.approx(30.0)
    assert row["wait_min"] == pytest.approx(60.0)


def test_issue_without_submission_counted_as_no_submission(tmp_path, monkeypatch):
    """AC3 (#8614)."""
    _write_config(tmp_path, monkeypatch)
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    queue.write_text("", encoding="utf-8")
    issue = 9003
    parent = "u-alone"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T12:00:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T12:05:00+09:00",
                wall_time_sec=300,
            ),
        ],
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    assert result["issues"] == []
    week = result["weeks"][0]
    assert week["no_submission"] == 1


def test_weekly_median_p90_and_top_wait(tmp_path, monkeypatch):
    """AC4 (#8614)."""
    _write_config(tmp_path, monkeypatch)
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    metric_rows: list[dict] = []
    queue_rows: list[dict] = []
    for idx in range(10):
        issue = 9100 + idx
        lead = (idx + 1) * 10
        submitted = datetime(2026, 12, 1, 8, 0, tzinfo=_TZ)
        done = submitted + timedelta(minutes=lead)
        queue_rows.append(
            _queue_row(
                issue=issue,
                requested_at=submitted.isoformat(),
            )
        )
        parent = f"u-{issue}"
        metric_rows.append(
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts=(done - timedelta(minutes=5)).isoformat(),
            )
        )
        metric_rows.append(
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished=done.isoformat(),
                wall_time_sec=60,
            )
        )
    _write_jsonl(queue, queue_rows)
    _write_jsonl(metrics, metric_rows)
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    week = result["weeks"][0]
    assert week["done_issues"] == 10
    assert week["leadtime_median_min"] == pytest.approx(55.0)
    assert week["leadtime_p90_min"] == pytest.approx(90.0)
    assert len(week["top_wait"]) == 5
    waits = [row["wait_min"] for row in week["top_wait"]]
    assert waits == sorted(waits, reverse=True)


def test_since_filters_by_done_time(tmp_path, monkeypatch):
    """AC5 (#8614)."""
    _write_config(tmp_path, monkeypatch)
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"

    issue_keep = 9200
    issue_drop = 9201
    keep_parent = "u-keep"
    drop_parent = "u-drop"
    queue_rows = [
        _queue_row(issue=issue_keep, requested_at="2026-11-30T20:00:00+09:00"),
        _queue_row(issue=issue_drop, requested_at="2026-11-29T10:00:00+09:00"),
    ]
    metric_rows = [
        _step_started(
            parent="u-keep-p1",
            issue=issue_keep,
            step="p1",
            ts="2026-11-30T22:00:00+09:00",
        ),
        _shell(
            uuid="u-keep-p1",
            issue=issue_keep,
            step="p1",
            finished="2026-11-30T22:30:00+09:00",
            wall_time_sec=1800,
        ),
        _step_started(
            parent=keep_parent,
            issue=issue_keep,
            step=_DONE_STEP,
            ts="2026-12-01T00:55:00+09:00",
        ),
        _shell(
            uuid=keep_parent,
            issue=issue_keep,
            step=_DONE_STEP,
            finished="2026-12-01T01:00:00+09:00",
            wall_time_sec=600,
        ),
        _step_started(
            parent=drop_parent,
            issue=issue_drop,
            step=_DONE_STEP,
            ts="2026-11-30T10:00:00+09:00",
        ),
        _shell(
            uuid=drop_parent,
            issue=issue_drop,
            step=_DONE_STEP,
            finished="2026-11-30T10:10:00+09:00",
            wall_time_sec=600,
        ),
    ]
    _write_jsonl(queue, queue_rows)
    _write_jsonl(metrics, metric_rows)
    from issuesmith.config import get_config

    since = datetime(2026, 12, 1, tzinfo=_TZ)
    result = compute(metrics, queue, config=get_config(), since=since)
    issues = {row["issue"] for row in result["issues"]}
    assert issue_drop not in issues
    assert issue_keep in issues
    keep = next(row for row in result["issues"] if row["issue"] == issue_keep)
    assert keep["run_min"] == pytest.approx(40.0)


def test_json_output_has_weeks_and_issues(tmp_path, monkeypatch):
    """AC6 (#8614)."""
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 9300
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    _write_jsonl(queue, [_queue_row(issue=issue, requested_at="2026-12-02T09:00:00+09:00")])
    parent = "u-9300"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-02T09:30:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-02T09:40:00+09:00",
                wall_time_sec=600,
            ),
        ],
    )
    from issuesmith.config import get_config

    proc = _run_cli(
        "--json",
        cwd=tmp_path,
        env_extra={"ISSUESMITH_CONFIG": str(tmp_path / "issuesmith.yaml")},
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "weeks" in payload and payload["weeks"]
    week = payload["weeks"][0]
    for key in (
        "done_issues",
        "leadtime_median_min",
        "leadtime_p90_min",
        "wait_ratio_median",
        "no_submission",
        "top_wait",
    ):
        assert key in week
    assert payload["issues"]
    issue_row = payload["issues"][0]
    for key in ("issue", "leadtime_min", "run_min", "wait_min", "wait_ratio"):
        assert key in issue_row

    direct = compute(metrics, queue, config=get_config())
    assert direct["issues"][0]["issue"] == issue


def test_cli_help_exits_zero():
    """AC7 (#8614)."""
    proc = _run_cli("--help")
    assert proc.returncode == 0


def _wait_reason_event(
    *,
    request_id: str,
    issue: int,
    reason: str | None,
    observed_at: str,
) -> dict:
    return {
        "event": "queue_wait_reason",
        "request_id": request_id,
        "issue": issue,
        "reason": reason,
        "observed_at": observed_at,
    }


def test_weekly_wait_by_reason_includes_unrecorded_remainder(tmp_path, monkeypatch):
    """Refs #8960 AC3 — unrecorded wait appears as reason null."""
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 9400
    request_id = "00000000-0000-4000-8000-000000000099"
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    submitted = "2026-12-01T10:00:00+09:00"
    _write_jsonl(
        queue,
        [
            {
                **_queue_row(issue=issue, requested_at=submitted),
                "request_id": request_id,
                "source": "test",
                "actor_kind": "automation",
            },
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="slot_full",
                observed_at="2026-12-01T10:00:00+09:00",
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="precondition",
                observed_at="2026-12-01T10:10:00+09:00",
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason=None,
                observed_at="2026-12-01T10:15:00+09:00",
            ),
        ],
    )
    parent = "u-9400"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T10:20:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T10:30:00+09:00",
                wall_time_sec=0,
            ),
        ],
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    week = result["weeks"][0]
    assert result["issues"][0]["wait_min"] == pytest.approx(30.0)
    by_reason = {row["reason"]: row for row in week["wait_by_reason"]}
    assert by_reason["slot_full"]["wait_min"] == pytest.approx(10.0)
    assert by_reason["precondition"]["wait_min"] == pytest.approx(5.0)
    assert by_reason[None]["wait_min"] == pytest.approx(15.0)


def test_weekly_wait_by_reason_text_matches_json_order(tmp_path, monkeypatch):
    """Refs #8960 AC4/AC5 — wait_by_reason ordering and text/JSON parity."""
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 9500
    request_id = "00000000-0000-4000-8000-000000000050"
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    _write_jsonl(
        queue,
        [
            {
                **_queue_row(issue=issue, requested_at="2026-12-01T10:00:00+09:00"),
                "request_id": request_id,
                "source": "test",
                "actor_kind": "automation",
            },
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="slot_full",
                observed_at="2026-12-01T10:00:00+09:00",
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="precondition",
                observed_at="2026-12-01T10:10:00+09:00",
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason=None,
                observed_at="2026-12-01T10:15:00+09:00",
            ),
        ],
    )
    parent = "u-9500"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T10:20:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T10:30:00+09:00",
                wall_time_sec=0,
            ),
        ],
    )
    from issuesmith.config import get_config
    from issuesmith.metrics_leadtime import format_text

    direct = compute(metrics, queue, config=get_config())
    week = direct["weeks"][0]
    reasons = week["wait_by_reason"]
    assert [row["reason"] for row in reasons] == [None, "slot_full", "precondition"]
    assert reasons[0]["wait_ratio"] == pytest.approx(0.50)
    assert reasons[1]["wait_ratio"] == pytest.approx(0.33)
    assert reasons[2]["wait_ratio"] == pytest.approx(0.17)
    text = format_text(direct)
    assert "No recorded reason: 15.0 min (50%)" in text
    assert "slot_full: 10.0 min (33%)" in text
    assert "precondition: 5.0 min (17%)" in text

    proc = _run_cli(
        "--json",
        cwd=tmp_path,
        env_extra={"ISSUESMITH_CONFIG": str(tmp_path / "issuesmith.yaml")},
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["weeks"][0]["wait_by_reason"] == week["wait_by_reason"]


def _andon_raised(*, andon_id: str, issue: int, kind: str, ts: str) -> dict:
    return {
        "event": "andon_raised",
        "ts": ts,
        "issue": issue,
        "kind": kind,
        "andon_id": andon_id,
    }


def _andon_answered(*, andon_id: str, issue: int, kind: str, ts: str) -> dict:
    return {
        "event": "andon_answered",
        "ts": ts,
        "issue": issue,
        "kind": kind,
        "andon_id": andon_id,
    }


def _leadtime_andon_fixture(
    tmp_path: Path,
    monkeypatch,
    *,
    metrics_rows: list[dict],
    include_answered: bool,
) -> tuple[Path, Path, int]:
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 10001
    andon_id = "a-decision-1"
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    _write_jsonl(
        queue,
        [_queue_row(issue=issue, requested_at="2026-12-01T10:00:00+09:00")],
    )
    parent = "u-10001"
    rows = [
        _andon_raised(
            andon_id=andon_id,
            issue=issue,
            kind="decision",
            ts="2026-12-01T10:05:00+09:00",
        ),
        _step_started(
            parent=parent,
            issue=issue,
            step=_DONE_STEP,
            ts="2026-12-01T10:20:00+09:00",
        ),
        _shell(
            uuid=parent,
            issue=issue,
            step=_DONE_STEP,
            finished="2026-12-01T10:30:00+09:00",
            wall_time_sec=0,
        ),
    ]
    if include_answered:
        rows.insert(
            1,
            _andon_answered(
                andon_id=andon_id,
                issue=issue,
                kind="decision",
                ts="2026-12-01T10:25:00+09:00",
            ),
        )
    rows.extend(metrics_rows)
    _write_jsonl(metrics, rows)
    return metrics, queue, issue


def test_answered_andon_wait_counted_by_kind(tmp_path, monkeypatch):
    """Refs #10392 AC4."""
    metrics, queue, _issue = _leadtime_andon_fixture(
        tmp_path, monkeypatch, metrics_rows=[], include_answered=True
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    week = result["weeks"][0]
    by_reason = {row["reason"]: row["wait_min"] for row in week["wait_by_reason"]}
    assert by_reason["andon:decision"] == pytest.approx(20.0)
    assert by_reason[None] == pytest.approx(10.0)


def test_unanswered_andon_counted_until_done(tmp_path, monkeypatch):
    """Refs #10392 AC5."""
    metrics, queue, _issue = _leadtime_andon_fixture(
        tmp_path, monkeypatch, metrics_rows=[], include_answered=False
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    week = result["weeks"][0]
    by_reason = {row["reason"]: row["wait_min"] for row in week["wait_by_reason"]}
    assert by_reason["andon:decision"] == pytest.approx(25.0)
    assert by_reason[None] == pytest.approx(5.0)


def test_wait_ratio_excludes_waiting_deps(tmp_path, monkeypatch):
    """Refs #10392 AC6."""
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 10002
    request_id = "00000000-0000-4000-8000-000000010002"
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    submitted = "2026-12-01T10:00:00+09:00"
    _write_jsonl(
        queue,
        [
            {
                **_queue_row(issue=issue, requested_at=submitted),
                "request_id": request_id,
                "source": "test",
                "actor_kind": "automation",
            },
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="waiting_deps",
                observed_at=submitted,
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason=None,
                observed_at="2026-12-01T10:40:00+09:00",
            ),
        ],
    )
    parent = "u-10002"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T10:50:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T11:00:00+09:00",
                wall_time_sec=600,
            ),
        ],
    )
    from issuesmith.config import get_config

    result = compute(metrics, queue, config=get_config())
    issue_row = result["issues"][0]
    assert issue_row["deps_wait_min"] == pytest.approx(40.0)
    assert issue_row["wait_ratio"] == pytest.approx(0.83)
    assert issue_row["wait_ratio_excl_deps"] == pytest.approx(0.5)
    week = result["weeks"][0]
    assert week["wait_ratio_excl_deps_median"] == pytest.approx(0.5)


def test_text_shows_wait_ratio_excl_deps(tmp_path, monkeypatch):
    """Refs #10392 AC7."""
    metrics = tmp_path / "metrics.jsonl"
    queue = tmp_path / "queue.jsonl"
    issue = 10003
    request_id = "00000000-0000-4000-8000-000000010003"
    _write_config(tmp_path, monkeypatch, metrics=metrics, queue=queue)
    submitted = "2026-12-01T10:00:00+09:00"
    _write_jsonl(
        queue,
        [
            {
                **_queue_row(issue=issue, requested_at=submitted),
                "request_id": request_id,
                "source": "test",
                "actor_kind": "automation",
            },
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason="waiting_deps",
                observed_at=submitted,
            ),
            _wait_reason_event(
                request_id=request_id,
                issue=issue,
                reason=None,
                observed_at="2026-12-01T10:40:00+09:00",
            ),
        ],
    )
    parent = "u-10003"
    _write_jsonl(
        metrics,
        [
            _step_started(
                parent=parent,
                issue=issue,
                step=_DONE_STEP,
                ts="2026-12-01T10:50:00+09:00",
            ),
            _shell(
                uuid=parent,
                issue=issue,
                step=_DONE_STEP,
                finished="2026-12-01T11:00:00+09:00",
                wall_time_sec=600,
            ),
        ],
    )
    from issuesmith.config import get_config
    from issuesmith.metrics_leadtime import format_text

    result = compute(metrics, queue, config=get_config())
    text = format_text(result)
    lines = text.splitlines()
    median_idx = next(i for i, line in enumerate(lines) if line.startswith("  Wait ratio median:"))
    assert lines[median_idx + 1] == "  Wait ratio median (excl. waiting_deps): 50%"
