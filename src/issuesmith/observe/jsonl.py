"""Shared JSONL parsing for the observer."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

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
