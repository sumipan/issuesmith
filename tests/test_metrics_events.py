"""Tests for metrics_events contract (#4422)."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.gate_registry import Violation
from issuesmith.metrics_events import append_event, record_step_started, serialize_violations
from issuesmith.repair import record_metrics
from issuesmith.scope_gate import record_p0_trip_metric


class TestSerializeViolations:

    def test_truncates_message_to_300_chars(self):
        long_msg = "x" * 301
        vs = [
            Violation(
                rule_id="r",
                severity="fail",
                message=long_msg,
                location="f.py",
                auto_fixable=False,
                fix_hint=None,
            )
        ]
        out = serialize_violations(vs)
        assert len(out[0]["message"]) == 300
        assert out[0]["message"] == "x" * 300


class TestRecordMetricsViolations:

    def test_omits_violations_key_when_not_provided(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        path = tmp_path / "metrics.jsonl"
        record_metrics(path, "requires_repair", "p1", 42)
        line = json.loads(path.read_text().strip())
        assert "violations" not in line


class TestAppendEvent:

    def test_omits_parent_uuid_when_env_empty(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        path = tmp_path / "metrics.jsonl"
        append_event(path, {"event": "requires_check", "step": "p1", "issue": 42})
        line = json.loads(path.read_text().strip())
        assert "parent_uuid" not in line
        assert "ts" in line

    def test_rule_ids_omitted_when_none(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        path = tmp_path / "metrics.jsonl"
        record_metrics(path, "requires_repair", "p1", 42)
        line = json.loads(path.read_text().strip())
        assert "rule_ids" not in line

    def test_rule_ids_included_when_provided(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        path = tmp_path / "metrics.jsonl"
        record_metrics(path, "requires_repair", "p1", 42, rule_ids=["lint.e501", "tests.fail"])
        line = json.loads(path.read_text().strip())
        assert line["rule_ids"] == ["lint.e501", "tests.fail"]


class TestRecordStepStarted:
    def _write_exec(self, path: Path, rows: list[dict]) -> None:
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_writes_step_started_from_exec_row(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        exec_path = tmp_path / "exec.jsonl"
        metrics_path = tmp_path / "metrics.jsonl"
        self._write_exec(
            exec_path,
            [
                {
                    "uuid": "u1",
                    "annotations": {"step_name": "p1"},
                    "idempotency_key": "issuesmith:impl:4401",
                }
            ],
        )
        import dataclasses

        paths = dataclasses.replace(
            get_config().paths,
            exec_jsonl=exec_path,
            metrics=metrics_path,
        )
        record_step_started(paths)
        line = json.loads(metrics_path.read_text().strip())
        assert line == {
            "event": "step_started",
            "parent_uuid": "u1",
            "issue": 4401,
            "step": "p1",
            "workflow": "impl",
            "ts": line["ts"],
        }
        datetime.fromisoformat(line["ts"])

    def test_writes_nothing_when_uuid_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        exec_path = tmp_path / "exec.jsonl"
        metrics_path = tmp_path / "metrics.jsonl"
        self._write_exec(exec_path, [{"uuid": "other", "annotations": {"step_name": "p1"}, "idempotency_key": "issuesmith:impl:4401"}])
        import dataclasses

        paths = dataclasses.replace(get_config().paths, exec_jsonl=exec_path, metrics=metrics_path)
        record_step_started(paths)
        assert not metrics_path.exists()

    def test_writes_nothing_when_step_name_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        exec_path = tmp_path / "exec.jsonl"
        metrics_path = tmp_path / "metrics.jsonl"
        self._write_exec(exec_path, [{"uuid": "u1", "annotations": {}, "idempotency_key": "issuesmith:impl:4401"}])
        import dataclasses

        paths = dataclasses.replace(get_config().paths, exec_jsonl=exec_path, metrics=metrics_path)
        record_step_started(paths)
        assert not metrics_path.exists()

    def test_writes_nothing_when_issue_not_numeric(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        exec_path = tmp_path / "exec.jsonl"
        metrics_path = tmp_path / "metrics.jsonl"
        self._write_exec(
            exec_path,
            [{"uuid": "u1", "annotations": {"step_name": "p1"}, "idempotency_key": "issuesmith:impl:abc"}],
        )
        import dataclasses

        paths = dataclasses.replace(get_config().paths, exec_jsonl=exec_path, metrics=metrics_path)
        record_step_started(paths)
        assert not metrics_path.exists()

    def test_swallows_read_errors(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        metrics_path = tmp_path / "metrics.jsonl"
        import dataclasses

        paths = dataclasses.replace(
            get_config().paths,
            exec_jsonl=tmp_path / "missing.jsonl",
            metrics=metrics_path,
        )
        record_step_started(paths)
        assert not metrics_path.exists()


class TestEngineParentUuid:
    def test_record_task_metrics_adds_parent_uuid(self, monkeypatch):
        monkeypatch.setenv("GHDAG_TASK_UUID", "u1")
        monkeypatch.setenv("METRICS_JSONL_PATH", "/tmp/test-metrics.jsonl")
        recorded: list = []

        class FakeRecorder:
            def record(self, metrics):
                recorded.append(metrics)

        monkeypatch.setattr("issuesmith.engine._metrics_recorder", lambda: FakeRecorder())
        from issuesmith.engine import _record_task_metrics

        _record_task_metrics(
            role="design",
            engine="claude",
            model="claude-sonnet-4-6",
            template="p1.md",
            status="success",
            started_at=0.0,
            finished_at=1.0,
            usage=None,
        )
        assert recorded[0].additional_tags["parent_uuid"] == "u1"

    def test_record_task_metrics_omits_parent_uuid_when_env_empty(self, monkeypatch):
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        monkeypatch.setenv("METRICS_JSONL_PATH", "/tmp/test-metrics.jsonl")
        recorded: list = []

        class FakeRecorder:
            def record(self, metrics):
                recorded.append(metrics)

        monkeypatch.setattr("issuesmith.engine._metrics_recorder", lambda: FakeRecorder())
        from issuesmith.engine import _record_task_metrics

        _record_task_metrics(
            role="design",
            engine="claude",
            model="claude-sonnet-4-6",
            template="p1.md",
            status="success",
            started_at=0.0,
            finished_at=1.0,
            usage=None,
        )
        assert "parent_uuid" not in recorded[0].additional_tags


class TestMetricsSink:

    def test_append_event_writes_to_task_records(self, tmp_path, monkeypatch):
        """#10355 AC1"""
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        records = tmp_path / "records.jsonl"
        metrics = tmp_path / "metrics.jsonl"
        monkeypatch.setenv("GHDAG_TASK_RECORDS", str(records))
        append_event(metrics, {"event": "requires_check", "step": "p1", "issue": 42})
        assert records.exists()
        line = json.loads(records.read_text().strip())
        assert line["event"] == "requires_check"
        assert line["step"] == "p1"
        assert line["issue"] == 42
        assert not metrics.exists()

    def test_llm_call_row_goes_to_task_records_unless_override(self, tmp_path, monkeypatch):
        """#10355 AC2"""
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        monkeypatch.delenv("METRICS_JSONL_PATH", raising=False)
        records = tmp_path / "records.jsonl"
        metrics = tmp_path / "metrics.jsonl"
        override = tmp_path / "override.jsonl"
        monkeypatch.setenv("GHDAG_TASK_RECORDS", str(records))
        import issuesmith.engine as engine_mod

        monkeypatch.setattr(engine_mod, "METRICS_FILE", metrics)
        from issuesmith.engine import _record_task_metrics

        _record_task_metrics(
            role="design",
            engine="claude",
            model="claude-sonnet-4-6",
            template="p1.md",
            status="success",
            started_at=0.0,
            finished_at=1.0,
            usage=None,
        )
        assert records.exists()
        line = json.loads(records.read_text().strip())
        assert line["role"] == "design"
        assert line["engine"] == "claude"
        assert not metrics.exists()

        records.unlink()
        monkeypatch.setenv("METRICS_JSONL_PATH", str(override))
        _record_task_metrics(
            role="design",
            engine="claude",
            model="claude-sonnet-4-6",
            template="p1.md",
            status="success",
            started_at=0.0,
            finished_at=1.0,
            usage=None,
        )
        assert override.exists()
        line = json.loads(override.read_text().strip())
        assert line["role"] == "design"
        assert not records.exists()

    def test_append_event_keeps_path_without_task_records(self, tmp_path, monkeypatch):
        """#10355 AC3"""
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
        metrics = tmp_path / "metrics.jsonl"
        append_event(metrics, {"event": "requires_check"})
        line = json.loads(metrics.read_text().strip())
        assert line["event"] == "requires_check"
        assert "ts" in line

    def test_p0_trip_row_follows_task_records(self, tmp_path, monkeypatch):
        """#10355 AC4"""
        monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
        records = tmp_path / "records.jsonl"
        metrics = tmp_path / "metrics.jsonl"
        monkeypatch.setenv("GHDAG_TASK_RECORDS", str(records))
        cfg = dataclasses.replace(get_config(), paths=dataclasses.replace(get_config().paths, metrics=metrics))
        record_p0_trip_metric(cfg, 7)
        assert records.exists()
        line = json.loads(records.read_text().strip())
        assert line["event"] == "scope_gate.p0_trip"
        assert line["issue_number"] == 7
        assert "timestamp" in line
        assert not metrics.exists()

    def test_src_does_not_spell_task_records_env(self):
        """#10355 AC5"""
        repo_root = Path(__file__).resolve().parents[1]
        src = repo_root / "src" / "issuesmith"
        result = subprocess.run(
            ["rg", "-l", "GHDAG_TASK_RECORDS", str(src)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert not result.stdout.strip()


class TestConftestGuards:
    def test_metrics_path_under_tmp(self, tmp_path_factory):
        basetemp = tmp_path_factory.getbasetemp().resolve()
        metrics = get_config().paths.metrics.resolve()
        assert metrics.is_relative_to(basetemp)

    def test_path_open_write_outside_tmp_raises(self):
        with pytest.raises(AssertionError, match="side effect outside tmp"):
            Path("outside.jsonl").open("a")


