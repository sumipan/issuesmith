"""Stdout blocks and JSONL records for tests failing on the base branch (#9981)."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from ghdag.io import read_jsonl

from issuesmith.config import IssuesmithConfig, get_config

_FENCE_OPEN = "```issuesmith-preexisting"
_FENCE_CLOSE_LINE = re.compile(r"^```[ \t]*$", re.MULTILINE)
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$", re.IGNORECASE)
_RECORD_BASENAME = "issuesmith-preexisting-failures.jsonl"


@dataclass(frozen=True)
class PreexistingFailure:
    test_id: str
    file: str
    base_commit: str
    command: tuple[str, ...]


@dataclass(frozen=True)
class PreexistingReport:
    target_repo: str
    base_branch: str
    failures: tuple[PreexistingFailure, ...]


def _find_fence_close(text: str, inner_start: int) -> int:
    match = _FENCE_CLOSE_LINE.search(text, inner_start)
    if match is None:
        return -1
    return match.start()


def _iter_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    start = 0
    while True:
        idx = text.find(_FENCE_OPEN, start)
        if idx < 0:
            break
        inner_start = idx + len(_FENCE_OPEN)
        if inner_start < len(text) and text[inner_start] == "\n":
            inner_start += 1
        close = _find_fence_close(text, inner_start)
        if close < 0:
            break
        blocks.append(text[inner_start:close].strip())
        start = close
    return blocks


def _load_payload(block: str) -> dict[str, Any] | None:
    try:
        loaded = json.loads(block)
    except json.JSONDecodeError:
        try:
            loaded = yaml.safe_load(block)
        except yaml.YAMLError:
            return None
    return loaded if isinstance(loaded, dict) else None


def _failure_from_raw(raw: Any) -> PreexistingFailure | None:
    if not isinstance(raw, dict):
        return None
    test_id = raw.get("test_id")
    base_commit = raw.get("base_commit")
    if not isinstance(test_id, str) or not test_id.strip():
        return None
    if not isinstance(base_commit, str) or not _COMMIT_RE.match(base_commit.strip()):
        return None
    file_val = raw.get("file")
    if not isinstance(file_val, str):
        file_val = ""
    command_raw = raw.get("command")
    if not isinstance(command_raw, list) or not command_raw:
        return None
    command: list[str] = []
    for item in command_raw:
        if not isinstance(item, str):
            return None
        command.append(item)
    return PreexistingFailure(
        test_id=test_id.strip(),
        file=file_val.strip().replace("\\", "/"),
        base_commit=base_commit.strip().lower(),
        command=tuple(command),
    )


def _report_from_payload(payload: dict[str, Any]) -> PreexistingReport | None:
    target_repo = payload.get("target_repo")
    base_branch = payload.get("base_branch")
    failures_raw = payload.get("failures")
    if not isinstance(target_repo, str) or not target_repo.strip():
        return None
    if not isinstance(base_branch, str) or not base_branch.strip():
        return None
    if not isinstance(failures_raw, list) or not failures_raw:
        return None
    failures: list[PreexistingFailure] = []
    for item in failures_raw:
        failure = _failure_from_raw(item)
        if failure is None:
            return None
        failures.append(failure)
    return PreexistingReport(
        target_repo=target_repo.strip(),
        base_branch=base_branch.strip(),
        failures=tuple(failures),
    )


def format_block(report: PreexistingReport) -> str:
    payload = {
        "target_repo": report.target_repo,
        "base_branch": report.base_branch,
        "failures": [
            {
                "test_id": failure.test_id,
                "file": failure.file,
                "base_commit": failure.base_commit,
                "command": list(failure.command),
            }
            for failure in report.failures
        ],
    }
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{_FENCE_OPEN}\n{line}\n```\n"


def parse_blocks(text: str) -> list[PreexistingReport]:
    reports: list[PreexistingReport] = []
    for block in _iter_blocks(text):
        payload = _load_payload(block)
        if payload is None:
            print(
                "[preexisting_failures] could not parse block as JSON or YAML",
                file=sys.stderr,
            )
            continue
        report = _report_from_payload(payload)
        if report is None:
            print(
                "[preexisting_failures] block rejected: invalid test_id or base_commit",
                file=sys.stderr,
            )
            continue
        reports.append(report)
    return reports


def record_path(config: IssuesmithConfig) -> Path:
    return config.paths.exec_jsonl.parent / _RECORD_BASENAME


def _failure_key(
    target_repo: str,
    failure: PreexistingFailure,
) -> tuple[str, PreexistingFailure]:
    return (target_repo, failure)


def append_records(
    path: Path,
    reports: Sequence[PreexistingReport],
    *,
    issue: int,
    step: str,
    recorded_at: datetime,
) -> None:
    if not reports:
        return
    seen: set[tuple[str, PreexistingFailure]] = set()
    rows: list[dict[str, Any]] = []
    ts = recorded_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    for report in reports:
        for failure in report.failures:
            key = _failure_key(report.target_repo, failure)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "recorded_at": ts,
                    "target_repo": report.target_repo,
                    "base_branch": report.base_branch,
                    "issue": issue,
                    "step": step,
                    "test_id": failure.test_id,
                    "file": failure.file,
                    "base_commit": failure.base_commit,
                    "command": list(failure.command),
                }
            )
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")


def read_records(path: Path) -> list[dict[str, Any]]:
    records, _skipped = read_jsonl(path)
    records.reverse()
    return records


def records_payload() -> list[dict[str, Any]]:
    return read_records(record_path(get_config()))


def base_failure_test_ids(
    records: Sequence[dict[str, Any]],
    *,
    target_repo: str,
    base_branch: str,
    base_commit: str,
    test_ids: Sequence[str],
) -> list[str]:
    """Return sorted ``test_ids`` when every id is recorded as failing on the base commit."""
    wanted = {str(t) for t in test_ids}
    if not wanted:
        return []
    commit = base_commit.strip().lower()
    found: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        test_id = record.get("test_id")
        if test_id not in wanted:
            continue
        rec_commit = record.get("base_commit")
        if (
            record.get("target_repo") == target_repo
            and record.get("base_branch") == base_branch
            and isinstance(rec_commit, str)
            and rec_commit.strip().lower() == commit
        ):
            found.add(test_id)
    return sorted(wanted) if found == wanted else []
