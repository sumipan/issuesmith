"""Aggregate lead-time and wait metrics from queue and execution logs."""

from __future__ import annotations

import json
import math
import statistics
import sys
from collections import defaultdict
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
            "metrics.done_step must be set in issuesmith.yaml metrics section"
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
        row = {
            "issue": issue,
            "submitted_at": submitted.isoformat(),
            "done_at": done_ts.isoformat(),
            "week": week_label,
            "leadtime_min": lead_sec / 60.0,
            "run_min": run_sec / 60.0,
            "wait_min": wait_sec / 60.0,
            "wait_ratio": round(wait_ratio, 2),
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
        weeks_out.append(
            {
                "week": week_label,
                "start": start_monday,
                "done_issues": len(rows),
                "leadtime_median_min": statistics.median(leadtimes) if leadtimes else None,
                "leadtime_p90_min": _nearest_rank_percentile(leadtimes, 0.9),
                "wait_ratio_median": statistics.median(wait_ratios) if wait_ratios else None,
                "no_submission": no_submission_by_week.get(week_label, 0),
                "top_wait": top_payload,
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
        lines.append(f"  No submission record: {week.get('no_submission', 0)}")
        lines.append("  Top waits:")
        for row in week.get("top_wait") or []:
            lines.append(
                f"    #{row['issue']}: lead {row['leadtime_min']:.1f} min,"
                f" wait {row['wait_min']:.1f} min"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    from issuesmith.cli_errors import ContractParser

    parser = ContractParser(command="metrics leadtime")
    parser.add_argument("--since", help="Include issues done on/after this date (YYYY-MM-DD)")
    parser.add_argument("--issue", type=int, help="Filter to one issue number")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON output")
    args = parser.parse_args(argv)

    from issuesmith.config import get_config

    cfg = get_config()
    metrics_path = cfg.paths.metrics
    queue_path = cfg.paths.queue
    if not metrics_path.exists():
        print(f"metrics leadtime: metrics file not found: {metrics_path}", file=sys.stderr)
        return 1
    if not queue_path.exists():
        print(f"metrics leadtime: queue file not found: {queue_path}", file=sys.stderr)
        return 1

    since_dt: datetime | None = None
    if args.since:
        try:
            since_dt = parse_since(args.since, ZoneInfo(cfg.timezone))
        except ValueError as exc:
            print(f"metrics leadtime: {exc}", file=sys.stderr)
            return 1

    try:
        result = compute(
            metrics_path,
            queue_path,
            config=cfg,
            since=since_dt,
            issue_filter=args.issue,
        )
    except ConfigError as exc:
        print(f"metrics leadtime: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(format_text(result))
    return 0


__all__ = ["compute", "format_text", "main"]
