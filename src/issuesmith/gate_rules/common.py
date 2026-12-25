from __future__ import annotations

import re

from issuesmith.scope_gate import parse_allow_paths_from_ctx


def strip_code_regions(body: str) -> str:
    """Return the text with fenced code blocks and inline code spans removed."""
    body = re.sub(r"```[\s\S]*?```", "", body)
    body = re.sub(r"`[^`\n]+`", "", body)
    return body


def _paths_from_metadata(metadata: dict, key: str) -> list[str]:
    raw = metadata.get(key)
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(p) for p in raw if p is not None and str(p).strip()]
    if isinstance(raw, str):
        return parse_allow_paths_from_ctx(raw)
    return []


def _parse_allow_paths(metadata: dict) -> list[str]:
    return _paths_from_metadata(metadata, "allow_paths")
