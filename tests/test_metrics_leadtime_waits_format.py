"""Wait reasons, andon waits, filters and text output of the lead-time metrics."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith.config import IssuesmithConfig, get_config, reset_config_cache
from issuesmith.metrics_leadtime import WAITING_DEPS_REASON, compute, format_text, main
from issuesmith.queue_store import QueueStore

DAY = datetime(2026, 1, 5, tzinfo=timezone.utc)
LATER_DAY = DAY + timedelta(days=7)


def at(hours: float, day: datetime = DAY) -> datetime:
    return day + timedelta(hours=hours)


@dataclass
class Env:
    config: IssuesmithConfig
    metrics: Path
    queue: Path
    store: QueueStore
    done_step: str
    metrics_rows: list[dict[str, Any]]
    queue_rows: list[dict[str, Any]]

    def issue_done(
        self, issue: int, submitted: datetime | None, done: datetime, run_sec: float = 600
    ) -> None:
        uuid = f"u{issue}-{done.isoformat()}"
        self.metrics_rows += [
            {
                "event": "step_started",
                "ts": (done - timedelta(minutes=10)).isoformat(),
                "issue": issue,
                "step": self.done_step,
                "parent_uuid": uuid,
            },
            {
                "uuid": uuid,
                "timestamp": done.isoformat(),
                "status": "success",
                "engine": "shell",
                "wall_time_sec": run_sec,
                "issue": issue,
            },
        ]
        if submitted is not None:
            self.queue_rows.append({"issue": issue, "requested_at": submitted.isoformat()})

    def andon(self, andon_id: str, issue: int, kind: str, raised: datetime,
              answered: datetime | None = None) -> None:
        self.metrics_rows.append(
            {"event": "andon_raised", "andon_id": andon_id, "issue": issue,
             "kind": kind, "ts": raised.isoformat()}
        )
        if answered is not None:
            self.metrics_rows.append(
                {"event": "andon_answered", "andon_id": andon_id, "issue": issue,
                 "ts": answered.isoformat()}
            )

    def reason(self, request_id: str, issue: int, reason: str | None, when: datetime) -> None:
        self.store.record_wait_reasons({request_id: (issue, reason)}, when)

    def raw_event(self, **fields: Any) -> None:
        row = {"event": "queue_wait_reason", "request_id": "r", "issue": 1,
               "reason": "x", "observed_at": at(0).isoformat(), **fields}
        row = {k: v for k, v in row.items() if v is not _MISSING}
        with self.queue.open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    def run(self, **kwargs: Any) -> dict[str, Any]:
        with self.metrics.open("w") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in self.metrics_rows)
        with self.queue.open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in self.queue_rows)
        self.queue_rows = []
        return compute(self.metrics, self.queue, config=self.config, **kwargs)


_MISSING = object()


@pytest.fixture
def env(tmp_config: Path, tmp_path: Path) -> Env:
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue.jsonl"),
        "queue_state": str(tmp_path / "queue-state.json"),
        "queue_lock": str(tmp_path / "queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    data["metrics"] = {**(data.get("metrics") or {}), "done_step": "test-done"}
    data["steps"] = {**(data.get("steps") or {}), "test-done": {"module": "x.y"}}
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    config = get_config()
    assert config.metrics.done_step == "test-done"
    store = QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "queue-state.json",
        lock_path=tmp_path / "queue.lock",
    )
    (tmp_path / "queue.jsonl").touch()
    return Env(config, tmp_path / "metrics.jsonl", tmp_path / "queue.jsonl", store,
               config.metrics.done_step, [], [])


def by_reason(result: dict[str, Any]) -> dict[str | None, float]:
    assert len(result["weeks"]) == 1
    return {r["reason"]: r["wait_min"] for r in result["weeks"][0]["wait_by_reason"]}


def test_wait_reason_events_read_from_queue_file(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.reason("r1", 1, "review", at(1))
    result = env.run()
    assert by_reason(result) == pytest.approx({"review": 60, None: 50})


def test_duplicate_wait_reason_events_count_once(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.reason("r1", 1, "review", at(1))
    env.raw_event(request_id="r1", reason="review", observed_at=at(1).isoformat())
    env.raw_event(request_id="r1", reason="review", observed_at=at(1).isoformat())
    assert by_reason(env.run()) == pytest.approx({"review": 60, None: 50})


def test_malformed_wait_reason_events_are_ignored(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    when = at(0.5).isoformat()
    env.raw_event(request_id=_MISSING, observed_at=when, reason="bad-missing-id")
    env.raw_event(request_id="", observed_at=when, reason="bad-empty-id")
    env.raw_event(request_id="b1", issue="1", observed_at=when, reason="bad-str-issue")
    env.raw_event(request_id="b2", issue=True, observed_at=when, reason="bad-bool-issue")
    env.raw_event(request_id="b3", observed_at="not-a-time", reason="bad-time")
    env.raw_event(request_id="b4", observed_at=when, reason=5)
    assert by_reason(env.run()) == pytest.approx({None: 110})


def test_recorded_time_clipped_to_submission_and_done(env: Env) -> None:
    env.issue_done(1, at(1), at(3))
    env.reason("early", 1, "before", at(0))
    env.reason("early", 1, None, at(1.5))
    env.reason("late", 1, "after", at(2.5))
    env.reason("late", 1, None, at(5))
    # recorded: 30 min before-submission-clipped + 30 min after-done-clipped
    assert by_reason(env.run()) == pytest.approx({"before": 30, "after": 30, None: 50})


def test_recorded_time_scaled_down_to_wait_time(env: Env) -> None:
    env.issue_done(1, at(0), at(2), run_sec=3600)
    env.reason("a", 1, "alpha", at(0))
    env.reason("a", 1, None, at(1))
    env.reason("b", 1, "beta", at(0))
    env.reason("b", 1, None, at(1))
    result = env.run()
    assert result["issues"][0]["wait_min"] == pytest.approx(60)
    assert by_reason(result) == pytest.approx({"alpha": 30, "beta": 30})


def test_andon_counts_as_reason_until_answered_or_done(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.andon("a1", 1, "design", at(0.5), at(1))
    env.andon("a2", 1, "review", at(1.5))
    assert by_reason(env.run()) == pytest.approx(
        {"andon:design": 30, "andon:review": 30, None: 50}
    )


def test_unrecorded_wait_has_no_reason(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    result = env.run()
    assert result["weeks"][0]["wait_by_reason"] == [
        {"reason": None, "wait_min": pytest.approx(110), "wait_ratio": 1.0}
    ]


def test_waiting_deps_reported_and_excluded_from_ratio(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.reason("r1", 1, WAITING_DEPS_REASON, at(0))
    env.reason("r1", 1, None, at(1))
    row = env.run()["issues"][0]
    assert row["deps_wait_min"] == pytest.approx(60)
    assert row["wait_ratio"] == pytest.approx(110 / 120, abs=0.01)
    assert row["wait_ratio_excl_deps"] == pytest.approx((110 - 60) / (120 - 60), abs=0.01)


def test_format_text_shows_numbers_and_reason_labels(env: Env) -> None:
    env.issue_done(7, at(0), at(2))
    env.andon("a1", 7, "design", at(0.5), at(1))
    text = format_text(env.run())
    assert "#7" in text
    assert "120.0" in text and "110.0" in text
    assert "andon:design" in text and "30.0" in text
    assert "No recorded reason" in text and "80.0" in text


def test_format_text_week_without_lead_times_is_na(env: Env) -> None:
    env.issue_done(7, None, at(2))
    result = env.run()
    assert result["weeks"][0]["leadtime_median_min"] is None
    assert "n/a" in format_text(result)


def test_since_drops_issues_done_earlier(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.issue_done(2, at(0, LATER_DAY), at(2, LATER_DAY))
    result = env.run(since=(DAY + timedelta(days=3)).date())
    assert [r["issue"] for r in result["issues"]] == [2]


def test_issue_filter_keeps_only_that_issue(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.issue_done(2, at(0), at(2))
    result = env.run(issue_filter=2)
    assert [r["issue"] for r in result["issues"]] == [2]


def test_done_without_prior_request_counts_as_no_submission(env: Env) -> None:
    env.issue_done(1, at(0), at(2))
    env.issue_done(3, at(5), at(2))
    result = env.run()
    assert [r["issue"] for r in result["issues"]] == [1]
    assert result["weeks"][0]["no_submission"] == 1


def test_main_applies_since_and_issue_options(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.issue_done(1, at(0), at(2))
    env.issue_done(2, at(0, LATER_DAY), at(2, LATER_DAY))
    env.issue_done(3, at(0, LATER_DAY), at(2, LATER_DAY))
    env.run()
    assert main(["--since", "2026-01-08", "--issue", "3", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["issue"] for r in out["issues"]] == [3]
    assert main(["--issue", "3"]) == 0
    assert "#3" in capsys.readouterr().out
