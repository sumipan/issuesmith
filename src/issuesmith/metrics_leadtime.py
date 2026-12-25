"""Aggregate lead-time and wait metrics from queue and execution logs."""

from __future__ import annotations

import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from issuesmith.config import ConfigError, IssuesmithConfig
from issuesmith.metrics_rework import (
    Execution,
    done_times,
    issue_from_row,
    load_jsonl,
    load_rows,
    parse_since,
    parse_timestamp,
    shell_by_uuid,
    step_executions,
    week_info,
)

WAITING_DEPS_REASON = "waiting_deps"


def _queue_requests(queue_path: Path, tz: ZoneInfo) -> dict[int, list[datetime]]:
    by_issue: dict[int, list[datetime]] = defaultdict(list)
    for row in load_jsonl(queue_path):
        issue = issue_from_row(row)
        if issue is None:
            continue
        requested = parse_timestamp(row.get("requested_at"), tz)
        if requested is not None:
            by_issue[issue].append(requested)
    for issue in by_issue:
        by_issue[issue].sort()
    return dict(by_issue)


def _submission_at(requests: list[datetime], done_ts: datetime) -> datetime | None:
    eligible = [ts for ts in requests if ts <= done_ts]
    if not eligible:
        return None
    return min(eligible)


def _last_done_per_issue(
    pairs: list[tuple[int, datetime]],
) -> dict[int, datetime]:
    out: dict[int, datetime] = {}
    for issue, done_ts in sorted(pairs, key=lambda item: (item[0], item[1])):
        out[issue] = done_ts
    return out


def _run_seconds(
    issue: int,
    submitted: datetime,
    done_ts: datetime,
    executions: list[Execution],
    shell_by_uuid: Mapping[str, dict[str, Any]],
) -> float:
    total = 0.0
    for ex in executions:
        if ex.issue != issue:
            continue
        if ex.ts < submitted or ex.ts > done_ts:
            continue
        shell = shell_by_uuid.get(ex.parent_uuid)
        if shell is None or str(shell.get("engine") or "") != "shell":
            continue
        wall = shell.get("wall_time_sec")
        if wall is None:
            continue
        try:
            total += float(wall)
        except (TypeError, ValueError):
            continue
    return total


def _nearest_rank_percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(fraction * len(ordered))
    return ordered[rank - 1]


@dataclass(frozen=True)
class _WaitReasonEvent:
    request_id: str
    issue: int
    reason: str | None
    observed_at: datetime


def _load_wait_reason_events(queue_path: Path, tz: ZoneInfo) -> list[_WaitReasonEvent]:
    events: list[_WaitReasonEvent] = []
    for row in load_jsonl(queue_path):
        if row.get("event") != "queue_wait_reason":
            continue
        request_id = row.get("request_id")
        issue = row.get("issue")
        if not isinstance(request_id, str) or not request_id:
            continue
        if not isinstance(issue, int) or isinstance(issue, bool):
            continue
        observed = parse_timestamp(row.get("observed_at"), tz)
        if observed is None:
            continue
        reason = row.get("reason")
        if reason is not None and not isinstance(reason, str):
            continue
        events.append(
            _WaitReasonEvent(
                request_id=request_id,
                issue=issue,
                reason=reason,
                observed_at=observed,
            )
        )
    return events


def _dedupe_wait_reason_events(events: list[_WaitReasonEvent]) -> list[_WaitReasonEvent]:
    by_request: dict[str, list[_WaitReasonEvent]] = defaultdict(list)
    for event in events:
        by_request[event.request_id].append(event)
    deduped: list[_WaitReasonEvent] = []
    for request_id in sorted(by_request):
        items = sorted(by_request[request_id], key=lambda e: e.observed_at)
        prev: tuple[str | None, datetime] | None = None
        for event in items:
            key = (event.reason, event.observed_at)
            if key == prev:
                continue
            deduped.append(event)
            prev = key
    return deduped


def _andon_wait_intervals(
    event_rows: list[dict[str, Any]],
    tz: ZoneInfo,
) -> list[_WaitReasonEvent]:
    raised: dict[str, tuple[int, str, datetime]] = {}
    answered: dict[str, datetime] = {}
    for row in event_rows:
        event = row.get("event")
        andon_id = row.get("andon_id")
        if not isinstance(andon_id, str) or not andon_id:
            continue
        issue = row.get("issue")
        if not isinstance(issue, int) or isinstance(issue, bool):
            continue
        if event == "andon_raised":
            kind = row.get("kind")
            if not isinstance(kind, str):
                continue
            ts = parse_timestamp(row.get("ts"), tz)
            if ts is None:
                continue
            raised[andon_id] = (issue, kind, ts)
        elif event == "andon_answered":
            ts = parse_timestamp(row.get("ts"), tz)
            if ts is not None:
                answered[andon_id] = ts
    out: list[_WaitReasonEvent] = []
    for andon_id, (issue, kind, start_ts) in raised.items():
        request_id = f"andon:{andon_id}"
        out.append(
            _WaitReasonEvent(
                request_id=request_id,
                issue=issue,
                reason=f"andon:{kind}",
                observed_at=start_ts,
            )
        )
        end_ts = answered.get(andon_id)
        if end_ts is not None:
            out.append(
                _WaitReasonEvent(
                    request_id=request_id,
                    issue=issue,
                    reason=None,
                    observed_at=end_ts,
                )
            )
    return out


def _clip_interval(
    start: datetime,
    end: datetime,
    window_start: datetime,
    window_end: datetime,
) -> float:
    lo = max(start, window_start)
    hi = min(end, window_end)
    if hi <= lo:
        return 0.0
    return (hi - lo).total_seconds()


def _recorded_wait_seconds_by_reason(
    events: list[_WaitReasonEvent],
    *,
    issue: int,
    submitted: datetime,
    done_ts: datetime,
    wait_cap_sec: float,
) -> dict[str | None, float]:
    by_request: dict[str, list[_WaitReasonEvent]] = defaultdict(list)
    for event in events:
        if event.issue != issue:
            continue
        by_request[event.request_id].append(event)
    totals: dict[str | None, float] = defaultdict(float)
    for request_id in by_request:
        items = sorted(by_request[request_id], key=lambda e: e.observed_at)
        for index, event in enumerate(items):
            if event.reason is None:
                continue
            end = items[index + 1].observed_at if index + 1 < len(items) else done_ts
            seconds = _clip_interval(
                event.observed_at,
                end,
                submitted,
                done_ts,
            )
            if seconds > 0:
                totals[event.reason] += seconds
    recorded = sum(totals.values())
    cap = max(wait_cap_sec, 0.0)
    if recorded > cap and recorded > 0:
        scale = cap / recorded
        return {reason: sec * scale for reason, sec in totals.items()}
    return dict(totals)


def _aggregate_week_wait_by_reason(
    issue_rows: list[dict[str, Any]],
    events: list[_WaitReasonEvent],
) -> list[dict[str, Any]]:
    totals: dict[str | None, float] = defaultdict(float)
    for row in issue_rows:
        submitted = datetime.fromisoformat(row["submitted_at"].replace("Z", "+00:00"))
        done_ts = datetime.fromisoformat(row["done_at"].replace("Z", "+00:00"))
        by_reason = _recorded_wait_seconds_by_reason(
            events,
            issue=int(row["issue"]),
            submitted=submitted,
            done_ts=done_ts,
            wait_cap_sec=float(row["wait_min"]) * 60.0,
        )
        for reason, sec in by_reason.items():
            totals[reason] += sec / 60.0
    week_wait_min = sum(float(r["wait_min"]) for r in issue_rows)
    recorded_min = sum(totals.values())
    remainder = max(week_wait_min - recorded_min, 0.0)
    rows: list[dict[str, Any]] = [
        {"reason": reason, "wait_min": minutes} for reason, minutes in totals.items()
    ]
    if remainder > 0:
        rows.append({"reason": None, "wait_min": remainder})
    total_wait = week_wait_min if week_wait_min > 0 else sum(r["wait_min"] for r in rows)
    out: list[dict[str, Any]] = []
    for row in rows:
        ratio = (row["wait_min"] / total_wait) if total_wait > 0 else 0.0
        out.append(
            {
                "reason": row["reason"],
                "wait_min": row["wait_min"],
                "wait_ratio": round(ratio, 2),
            }
        )
    out.sort(
        key=lambda r: (
            -r["wait_min"],
            r["reason"] is None,
            r["reason"] or "",
        )
    )
    return out


def _format_reason_label(reason: str | None) -> str:
    if reason is None:
        return "No recorded reason"
    return reason


def compute(
    metrics_path: Path,
    queue_path: Path,
    *,
    config: IssuesmithConfig,
    since: date | datetime | None = None,
    issue_filter: int | None = None,
) -> dict[str, Any]:
    if not config.metrics.done_step:
        raise ConfigError(
            "metrics.done_step must be set in issuesmith.yaml metrics section",
            hint=(
                "set metrics.done_step in issuesmith.yaml to the step "
                "that marks an issue done"
            ),
        )
    tz = ZoneInfo(config.timezone)
    since_dt: datetime | None = None
    if since is not None:
        if isinstance(since, datetime):
            since_dt = since.astimezone(tz) if since.tzinfo else since.replace(tzinfo=tz)
        else:
            since_dt = datetime(since.year, since.month, since.day, tzinfo=tz)

    event_rows, task_rows, _skipped_rows = load_rows(
        metrics_path,
        tz,
        since_dt=None,
        issue_filter=issue_filter,
    )
    shell_rows_by_uuid = shell_by_uuid(task_rows)
    step_started = step_executions(event_rows)
    all_executions = sorted(step_started.values(), key=lambda ex: (ex.issue, ex.step, ex.ts))
    done_step = config.metrics.done_step
    done_pairs = done_times(all_executions, shell_rows_by_uuid, done_step, tz)
    done_by_issue = _last_done_per_issue(done_pairs)
    queue_by_issue = _queue_requests(queue_path, tz)
    queue_wait_events = _load_wait_reason_events(queue_path, tz)
    andon_wait_events = _andon_wait_intervals(event_rows, tz)
    wait_events = _dedupe_wait_reason_events(queue_wait_events + andon_wait_events)

    issues_out: list[dict[str, Any]] = []
    no_submission_by_week: dict[str, int] = defaultdict(int)
    by_week: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for issue, done_ts in sorted(done_by_issue.items()):
        if since_dt is not None and done_ts < since_dt:
            continue
        week_label, _ = week_info(done_ts)
        requests = queue_by_issue.get(issue, [])
        submitted = _submission_at(requests, done_ts)
        if submitted is None:
            no_submission_by_week[week_label] += 1
            continue
        lead_sec = (done_ts - submitted).total_seconds()
        run_sec = _run_seconds(issue, submitted, done_ts, all_executions, shell_rows_by_uuid)
        wait_sec = max(lead_sec - run_sec, 0.0)
        wait_ratio = (wait_sec / lead_sec) if lead_sec > 0 else 0.0
        by_reason = _recorded_wait_seconds_by_reason(
            wait_events,
            issue=issue,
            submitted=submitted,
            done_ts=done_ts,
            wait_cap_sec=wait_sec,
        )
        deps_sec = by_reason.get(WAITING_DEPS_REASON, 0.0)
        denom = lead_sec - deps_sec
        if denom > 0:
            wait_ratio_excl_deps = round((wait_sec - deps_sec) / denom, 2)
        else:
            wait_ratio_excl_deps = 0.0
        row = {
            "issue": issue,
            "submitted_at": submitted.isoformat(),
            "done_at": done_ts.isoformat(),
            "week": week_label,
            "leadtime_min": lead_sec / 60.0,
            "run_min": run_sec / 60.0,
            "wait_min": wait_sec / 60.0,
            "wait_ratio": round(wait_ratio, 2),
            "deps_wait_min": deps_sec / 60.0,
            "wait_ratio_excl_deps": wait_ratio_excl_deps,
        }
        issues_out.append(row)
        by_week[week_label].append(row)

    weeks_out: list[dict[str, Any]] = []
    week_keys = sorted(
        set(by_week) | set(no_submission_by_week),
        key=lambda w: (int(w.split("-W")[0]), int(w.split("-W")[1])),
    )
    for week_label in week_keys:
        rows = by_week.get(week_label, [])
        leadtimes = [r["leadtime_min"] for r in rows]
        wait_ratios = [r["wait_ratio"] for r in rows]
        wait_ratios_excl_deps = [r["wait_ratio_excl_deps"] for r in rows]
        top_wait = sorted(
            rows,
            key=lambda r: (-r["wait_min"], r["issue"]),
        )[:5]
        top_payload = [
            {
                "issue": r["issue"],
                "leadtime_min": r["leadtime_min"],
                "wait_min": r["wait_min"],
            }
            for r in top_wait
        ]
        start_monday = None
        if rows:
            _, start_monday = week_info(
                datetime.fromisoformat(rows[0]["done_at"].replace("Z", "+00:00")).astimezone(tz)
            )
        if start_monday is None:
            year, week_num = week_label.split("-W")
            start_monday = date.fromisocalendar(int(year), int(week_num), 1).isoformat()
        wait_by_reason = _aggregate_week_wait_by_reason(rows, wait_events) if rows else []
        weeks_out.append(
            {
                "week": week_label,
                "start": start_monday,
                "done_issues": len(rows),
                "leadtime_median_min": statistics.median(leadtimes) if leadtimes else None,
                "leadtime_p90_min": _nearest_rank_percentile(leadtimes, 0.9),
                "wait_ratio_median": statistics.median(wait_ratios) if wait_ratios else None,
                "wait_ratio_excl_deps_median": (
                    statistics.median(wait_ratios_excl_deps)
                    if wait_ratios_excl_deps
                    else None
                ),
                "no_submission": no_submission_by_week.get(week_label, 0),
                "top_wait": top_payload,
                "wait_by_reason": wait_by_reason,
            }
        )

    since_str = since_dt.date().isoformat() if since_dt is not None else None
    return {
        "since": since_str,
        "timezone": config.timezone,
        "weeks": weeks_out,
        "issues": issues_out,
    }


def format_text(result: Mapping[str, Any]) -> str:
    lines: list[str] = []
    for week in result.get("weeks") or []:
        lines.append(f"Week {week['week']} (from {week['start']})")
        lines.append(f"  Done issues: {week.get('done_issues', 0)}")
        med = week.get("leadtime_median_min")
        p90 = week.get("leadtime_p90_min")
        med_text = f"{med:.1f}" if med is not None else "n/a"
        p90_text = f"{p90:.1f}" if p90 is not None else "n/a"
        lines.append(f"  Lead time median / p90 (min): {med_text} / {p90_text}")
        wr = week.get("wait_ratio_median")
        wr_text = f"{wr:.0%}" if wr is not None else "n/a"
        lines.append(f"  Wait ratio median: {wr_text}")
        wr_excl = week.get("wait_ratio_excl_deps_median")
        wr_excl_text = f"{wr_excl:.0%}" if wr_excl is not None else "n/a"
        lines.append(
            f"  Wait ratio median (excl. waiting_deps): {wr_excl_text}"
        )
        lines.append(f"  No submission record: {week.get('no_submission', 0)}")
        lines.append("  Top waits:")
        for row in week.get("top_wait") or []:
            lines.append(
                f"    #{row['issue']}: lead {row['leadtime_min']:.1f} min,"
                f" wait {row['wait_min']:.1f} min"
            )
        wait_by_reason = week.get("wait_by_reason") or []
        if wait_by_reason:
            lines.append("  Wait by reason:")
            for row in wait_by_reason:
                label = _format_reason_label(row.get("reason"))
                ratio = row.get("wait_ratio")
                ratio_text = f"{ratio:.0%}" if ratio is not None else "0%"
                lines.append(
                    f"    {label}: {row['wait_min']:.1f} min ({ratio_text})"
                )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def payload(
    since: str | None,
    *,
    issue: int | None = None,
) -> dict[str, Any]:
    from issuesmith.config import get_config
    from issuesmith.errors import IssuesmithError

    cfg = get_config()
    metrics_path = cfg.paths.metrics
    queue_path = cfg.paths.queue
    if not metrics_path.exists():
        raise IssuesmithError(
            f"metrics file not found: {metrics_path}",
            code="NOT_FOUND",
            hint=(
                "check paths.metrics in issuesmith.yaml; "
                "the file is created when steps record metrics"
            ),
        )
    if not queue_path.exists():
        raise IssuesmithError(
            f"queue file not found: {queue_path}",
            code="NOT_FOUND",
            hint="check paths.queue in issuesmith.yaml",
        )

    since_dt: datetime | None = None
    if since:
        try:
            since_dt = parse_since(since, ZoneInfo(cfg.timezone))
        except ValueError as exc:
            raise IssuesmithError(
                str(exc), code="INVALID_VALUE", hint="use --since YYYY-MM-DD"
            ) from exc

    try:
        return compute(
            metrics_path,
            queue_path,
            config=cfg,
            since=since_dt,
            issue_filter=issue,
        )
    except ConfigError as exc:
        raise IssuesmithError(
            str(exc), code="CONFIG_ERROR", hint=exc.hint
        ) from exc


def main(argv: list[str] | None = None) -> int:
    from issuesmith.cli_errors import ContractParser, fail
    from issuesmith.errors import IssuesmithError

    parser = ContractParser(command="metrics leadtime")
    parser.add_argument("--since", help="Include issues done on/after this date (YYYY-MM-DD)")
    parser.add_argument("--issue", type=int, help="Filter to one issue number")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON output")
    args = parser.parse_args(argv)

    try:
        result = payload(args.since, issue=args.issue)
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint, output_json=args.as_json)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(format_text(result))
    return 0


__all__ = ["compute", "format_text", "main"]
