"""Exec idempotency-key parsing for the observer."""

from __future__ import annotations

from ghdag.io import parse_idempotency_key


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


def workflow_from_exec_key(key: object) -> str | None:
    """Return the workflow head of an exec.jsonl key, tolerating an empty handler."""
    parsed = parse_exec_key(key)
    if parsed is not None:
        return parsed[0]
    if not isinstance(key, str):
        return None
    parts = key.split(":", 2)
    if len(parts) == 3 and parts[1] == "":
        relaxed = parse_idempotency_key(f"{parts[0]}:_:{parts[2]}")
        if relaxed is not None:
            return relaxed[0]
    return None
