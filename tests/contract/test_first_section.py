"""Behavior of contract.first_section (issuesmith #8483)."""

from __future__ import annotations

from issuesmith.contract import first_section


def test_returns_first_section_when_heading_repeated() -> None:
    """Refs #8483 — duplicate H2 headings resolve to the first section body."""
    body = "## Design\nfirst block\n## Design\nsecond block\n## Other\n"
    assert first_section(body, "Design") == "first block\n"


def test_returns_none_when_heading_missing() -> None:
    assert first_section("## Background\nonly one\n", "Design") is None
