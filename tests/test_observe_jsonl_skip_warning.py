import json
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from issuesmith import observe as ob
from issuesmith.observe.dag_state import load_dag_states

NOW = datetime.now(timezone.utc)
EXEC = [{"idempotency_key": "ns:develop:7:1", "uuid": u} for u in ("u1", "u2")]
SYSTEMIC_EXEC = [
    {
        "idempotency_key": f"ns:develop:{i}:1",
        "uuid": f"t{i}",
        "annotations": {"step_name": "s"},
    }
    for i in (1, 2, 3)
]


def _real_metrics_rows(tmp_path):
    """Rows written by the production metrics writer."""
    from issuesmith.engine import _record_task_metrics

    path = tmp_path / "real-metrics.jsonl"
    now = time.time()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("issuesmith.engine.get_config", lambda: NS(paths=NS(metrics=path)))
        mp.delenv("GHDAG_TASK_RECORDS", raising=False)
        for i in (1, 2, 3):
            mp.setenv("GHDAG_TASK_UUID", f"t{i}")
            _record_task_metrics(
                role="r", engine="e", model="m", template=None, status="failed",
                started_at=now - 5, finished_at=now, usage=None, failure_class="TIMEOUT",
            )
    return [json.loads(line) for line in path.read_text().splitlines()]


def _call(name, tmp_path, p, exec_path=None):
    done = tmp_path / "state" / "done"
    paths = NS(exec_jsonl=exec_path or p, metrics=p, done_dir=done)
    obs = NS(workflows=[], task_timeout_minutes=30)
    cfg = NS(label_namespace="ns", workflow_name=lambda: "ns", paths=paths, observe=obs)
    snap = NS(in_flight=[], observe_failure_watch_since="x", observe_unstarted_first_seen=[])
    if name == "dag":
        return load_dag_states(p, done, done.parent / "running", workflow="ns")
    return {
        "orphan": lambda: ob._detect_orphan_exec(snap, cfg),
        "known": lambda: ob._known_exec_uuids(cfg),
        "unstarted": lambda: ob._detect_unstarted_tasks(snap, None, cfg, None, NOW),
        "systemic": lambda: ob._detect_systemic_failure(
            snap, cfg, metrics_path=p, window_minutes=60, min_issues=2, now=NOW
        ),
    }[name]()


@pytest.mark.parametrize(
    ("name", "rows"),
    [("orphan", EXEC), ("known", EXEC), ("unstarted", EXEC), ("systemic", "metrics"), ("dag", EXEC)],
)
def test_unparseable_lines_warn_once(name, rows, tmp_path, caplog):
    clean, broken = tmp_path / "clean.jsonl", tmp_path / "broken.jsonl"
    exec_path = None
    if rows == "metrics":
        exec_path = tmp_path / "exec.jsonl"
        exec_path.write_text(
            "".join(json.dumps(r) + "\n" for r in SYSTEMIC_EXEC), encoding="utf-8"
        )
        rows = _real_metrics_rows(tmp_path)
    lines = [json.dumps(r) for r in rows]
    clean.write_text("\n".join(lines) + "\n", encoding="utf-8")
    broken.write_text(
        "\n".join([lines[0], "{bad", *lines[1:], "[1]", '{"half": ']) + "\n", encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING):
        expected = _call(name, tmp_path, clean, exec_path)
        assert not caplog.records
        actual = _call(name, tmp_path, broken, exec_path)
    assert actual == expected and expected
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "3" in record.getMessage() and str(broken) in record.getMessage()
