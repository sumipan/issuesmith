"""Both reports count a completion recorded under any name listed in ``metrics.done_step``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith.config import IssuesmithConfig, load_config, reset_config_cache
from issuesmith.metrics_leadtime import compute as leadtime_compute
from issuesmith.metrics_rework import compute as rework_compute

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
CURRENT = "merge"
FORMER = "finish"


def _config(
    pytestconfig: pytest.Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    done_step: Any,
) -> IssuesmithConfig:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue.jsonl"),
        "queue_state": str(tmp_path / "queue-state.json"),
        "queue_lock": str(tmp_path / "queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    data["metrics"] = {**(data.get("metrics") or {}), "done_step": done_step}
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    return load_config(path)


def _rows(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = []
    for issue, step in ((1, CURRENT), (2, FORMER), (3, "design")):
        uuid = f"u{issue}"
        rows += [
            {
                "event": "step_started",
                "ts": "2026-03-03T10:00:00+00:00",
                "issue": issue,
                "step": step,
                "parent_uuid": uuid,
            },
            {
                "uuid": uuid,
                "timestamp": "2026-03-03T11:00:00+00:00",
                "status": "success",
                "engine": "shell",
                "wall_time_sec": 60,
                "issue": issue,
            },
        ]
        queue.append({"issue": issue, "requested_at": "2026-03-03T09:00:00+00:00"})
    (tmp_path / "metrics.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "queue.jsonl").write_text("".join(json.dumps(r) + "\n" for r in queue))


def test_list_loads_in_written_order(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(pytestconfig, tmp_path, monkeypatch, [CURRENT, FORMER])
    assert cfg.metrics.done_step == (CURRENT, FORMER)
    assert cfg.metrics.done_steps == (CURRENT, FORMER)


def test_string_setting_stays_a_string(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(pytestconfig, tmp_path, monkeypatch, CURRENT)
    assert cfg.metrics.done_step == CURRENT
    assert cfg.metrics.done_steps == (CURRENT,)


def test_rework_counts_either_name(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rows(tmp_path)
    cfg = _config(pytestconfig, tmp_path, monkeypatch, [CURRENT, FORMER])
    result = rework_compute(tmp_path / "metrics.jsonl", config=cfg)
    assert sum(w["done_issues"] for w in result["weeks"]) == 2

    single = _config(pytestconfig, tmp_path, monkeypatch, CURRENT)
    result = rework_compute(tmp_path / "metrics.jsonl", config=single)
    assert sum(w["done_issues"] for w in result["weeks"]) == 1


def test_leadtime_counts_either_name(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rows(tmp_path)
    cfg = _config(pytestconfig, tmp_path, monkeypatch, [CURRENT, FORMER])
    result = leadtime_compute(tmp_path / "metrics.jsonl", tmp_path / "queue.jsonl", config=cfg)
    assert sorted(i["issue"] for i in result["issues"]) == [1, 2]

    single = _config(pytestconfig, tmp_path, monkeypatch, CURRENT)
    result = leadtime_compute(tmp_path / "metrics.jsonl", tmp_path / "queue.jsonl", config=single)
    assert sorted(i["issue"] for i in result["issues"]) == [1]
