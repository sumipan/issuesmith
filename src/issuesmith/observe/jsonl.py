"""Shared JSONL parsing for the observer."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ghdag.io.exec_jsonl import parse_idempotency_key

logger = logging.getLogger(__name__)


def parse_jsonl_lines(text: str, path: Path) -> list[Any]:
    """Return the parsed value of every non-blank line of *text*.

    Lines that fail ``json.loads`` are skipped. When at least one line was
    skipped, log one WARNING naming *path* and the number of skipped lines.
    """
    rows: list[Any] = []
    skipped = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            skipped += 1
    if skipped:
        logger.warning("skipped %d unparseable line(s) in %s", skipped, path)
    return rows


def parse_exec_key(key: object) -> tuple[str, str, int, int] | None:
    """Parse ``<workflow>:<handler>:<issue>[:<generation>]``.

    Returns ``(workflow, handler, issue, generation)``; generation is ``0`` for a
    3-part key. ``None`` for anything ghdag does not accept.
    """
    return parse_idempotency_key(key)  # type: ignore[arg-type]


def issue_from_exec_key(key: object) -> int | None:
    """Return the issue number of an exec.jsonl key, tolerating an empty handler."""
    parsed = parse_exec_key(key)
    if parsed is not None:
        return parsed[2]
    if not isinstance(key, str):
        return None
    parts = key.split(":", 2)
    if len(parts) == 3 and parts[1] == "":
        relaxed = parse_idempotency_key(f"{parts[0]}:_:{parts[2]}")
        if relaxed is not None:
            return relaxed[2]
    return None
