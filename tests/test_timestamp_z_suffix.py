from __future__ import annotations

import json
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith import metrics_leadtime, metrics_rework
from issuesmith.config import IssuesmithConfig, get_config, reset_config_cache
from issuesmith.lanes import count_merge_done_since
from issuesmith.observe import _parse_issue_time

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture(autouse=True)
def _config(pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue.jsonl"),
        "queue_state": str(tmp_path / "queue-state.json"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    data["metrics"] = {**(data.get("metrics") or {}), "done_step": "done"}
    (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    reset_config_cache()
    yield
    reset_config_cache()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _metrics_rows(suffix: str, *, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {
            "event": "step_started",
            "ts": f"2026-01-05T01:00:00{suffix}",
            "issue": 1,
            "step": "implement",
            "parent_uuid": "p1",
        },
        {
            "event": "step_started",
            "ts": f"2026-01-05T02:00:00{suffix}",
            "issue": 1,
            "step": "implement",
            "parent_uuid": "p2",
        },
        {
            "event": "step_started",
            "ts": f"2026-01-05T03:00:00{suffix}",
            "issue": 1,
            "step": "done",
            "parent_uuid": "p3",
        },
        {
            "uuid": "p3",
            "timestamp": f"2026-01-05T03:30:00{suffix}",
            "status": "success",
            "engine": "shell",
            "wall_time_sec": 60,
            "issue": 1,
        },
    ]
    return rows + (extra or [])


def _queue_rows(suffix: str) -> list[dict[str, Any]]:
    return [{"issue": 1, "requested_at": f"2026-01-05T00:00:00{suffix}"}]


def _config_obj() -> IssuesmithConfig:
    return get_config()


def test_metrics_rework_z_equals_offset(tmp_path: Path) -> None:
    config = _config_obj()
    results = []
    for suffix in ("Z", "+00:00"):
        path = tmp_path / f"m-{suffix[0]}.jsonl"
        _write_jsonl(path, _metrics_rows(suffix))
        results.append(metrics_rework.compute(path, config=config))
    assert results[0] == results[1]
    assert results[0]["skipped_rows"] == 0


def test_metrics_rework_bad_timestamp_treated_as_missing(tmp_path: Path) -> None:
    config = _config_obj()
    bad = {"event": "step_started", "ts": "not-a-time", "issue": 2, "step": "x", "parent_uuid": "q"}
    missing = {"event": "step_started", "issue": 2, "step": "x", "parent_uuid": "q"}
    out = []
    for name, extra in (("bad", bad), ("missing", missing)):
        path = tmp_path / f"{name}.jsonl"
        _write_jsonl(path, _metrics_rows("Z", extra=[extra]))
        out.append(metrics_rework.compute(path, config=config))
    assert out[0] == out[1]
    assert out[0]["skipped_rows"] == 1


def test_metrics_leadtime_z_equals_offset(tmp_path: Path) -> None:
    config = _config_obj()
    results = []
    for suffix in ("Z", "+00:00"):
        mpath = tmp_path / f"m-{suffix[0]}.jsonl"
        qpath = tmp_path / f"q-{suffix[0]}.jsonl"
        _write_jsonl(mpath, _metrics_rows(suffix))
        _write_jsonl(qpath, _queue_rows(suffix))
        results.append(metrics_leadtime.compute(mpath, qpath, config=config))
    assert results[0] == results[1]
    assert len(results[0]["issues"]) >= 1


class _Client:
    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self.issues = issues

    def api_request(self, path: str, paginate: bool = False) -> list[dict[str, Any]]:
        return self.issues


def _closed(number: int, closed_at: str, label: str) -> dict[str, Any]:
    return {"number": number, "closed_at": closed_at, "labels": [{"name": label}]}


def test_count_merge_done_since_z_equals_offset() -> None:
    config = _config_obj()
    label = config.terminal_labels[0]
    since = "2026-01-01T00:00:00+00:00"
    counts = []
    for suffix in ("Z", "+00:00"):
        client = _Client([_closed(10, f"2026-01-02T03:04:05{suffix}", label)])
        counts.append(count_merge_done_since(client, since, config))
    assert counts[0] == counts[1] == 1


def test_count_merge_done_since_skips_bad_timestamp() -> None:
    config = _config_obj()
    label = config.terminal_labels[0]
    client = _Client(
        [
            _closed(10, "not-a-time", label),
            _closed(11, "2026-01-02T03:04:05Z", label),
        ]
    )
    assert count_merge_done_since(client, "2026-01-01T00:00:00+00:00", config) == 1


def test_parse_issue_time_z_equals_offset() -> None:
    z = _parse_issue_time("2026-01-02T03:04:05Z")
    offset = _parse_issue_time("2026-01-02T03:04:05+00:00")
    assert z is not None and z == offset
    assert z.utcoffset() == timezone.utc.utcoffset(None)
    assert _parse_issue_time("not-a-time") is None
