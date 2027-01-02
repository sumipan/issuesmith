"""Machine-readable task failure records in Issue comments."""
from __future__ import annotations

import re
from typing import Any

import yaml

COMMENT_MARKER = "<!-- issuesmith-task-failure -->"
_FENCE_OPEN = "```issuesmith-task-failure"
_FENCE_CLOSE_LINE = re.compile(r"^```[ \t]*$", re.MULTILINE)

# Applied in order; private keys first so a key body is not cut up by shorter patterns.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
    ),
    ("github_token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}")),
    ("api_key", re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}")),
    (
        "aws_access_key_id",
        re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"),
    ),
    ("url_credentials", re.compile(r"(?<=x-access-token:)[^@\s/]+(?=@)")),
)


def redact_secrets(text: str) -> str:
    """Replace known secret formats in ``text`` with ``[REDACTED:<name>]``; keep the rest."""
    for name, pattern in _SECRET_PATTERNS:
        text = pattern.sub(f"[REDACTED:{name}]", text)
    return text


def _find_fence_close(text: str, inner_start: int) -> int:
    match = _FENCE_CLOSE_LINE.search(text, inner_start)
    if match is None:
        return -1
    return match.start()


def _iter_new_format_blocks(body: str) -> list[str]:
    blocks: list[str] = []
    start = 0
    while True:
        idx = body.find(_FENCE_OPEN, start)
        if idx < 0:
            break
        inner_start = idx + len(_FENCE_OPEN)
        if inner_start < len(body) and body[inner_start] == "\n":
            inner_start += 1
        close = _find_fence_close(body, inner_start)
        if close < 0:
            break
        blocks.append(body[inner_start:close])
        start = close
    return blocks


def _normalize_record(raw: dict[str, Any]) -> dict[str, object] | None:
    task = raw.get("task")
    if not isinstance(task, str) or not task:
        return None
    step = raw.get("step")
    failure_class = raw.get("failure_class")
    stderr_tail = raw.get("stderr_tail")
    returncode = raw.get("returncode")
    if not isinstance(step, str):
        step = ""
    if not isinstance(failure_class, str):
        failure_class = ""
    if not isinstance(stderr_tail, str):
        stderr_tail = ""
    if not isinstance(returncode, int):
        returncode = None
    return {
        "task": task,
        "step": step,
        "returncode": returncode,
        "failure_class": failure_class,
        "stderr_tail": stderr_tail,
    }


def _load_new_format_block(block: str) -> dict[str, object] | None:
    try:
        loaded = yaml.safe_load(block)
    except yaml.YAMLError:
        return None
    if not isinstance(loaded, dict):
        return None
    return _normalize_record(loaded)


def parse_records(comment_body: str) -> list[dict[str, object]]:
    """Return failure records from a comment body in document order."""
    records: list[dict[str, object]] = []
    for block in _iter_new_format_blocks(comment_body):
        record = _load_new_format_block(block)
        if record is not None:
            records.append(record)
    return records


def format_record(
    *,
    task_uuid: str,
    step: str,
    returncode: int,
    failure_class: str,
    stderr_tail: str,
) -> str:
    data = {
        "task": task_uuid,
        "step": step,
        "returncode": returncode,
        "failure_class": failure_class,
        "stderr_tail": stderr_tail,
    }
    body = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return f"{_FENCE_OPEN}\n{body}{'```'}\n"


def failure_details_from_comments(
    comments: list[dict],
    task_uuid: str,
) -> tuple[str, str]:
    """Return the latest failure_class and stderr_tail for ``task_uuid``."""
    failure_class = ""
    stderr_tail = ""
    for comment in comments:
        for record in parse_records(str(comment.get("body") or "")):
            if record.get("task") != task_uuid:
                continue
            fc = record.get("failure_class")
            st = record.get("stderr_tail")
            if isinstance(fc, str):
                failure_class = fc
            if isinstance(st, str):
                stderr_tail = st
    return failure_class, stderr_tail
