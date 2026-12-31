"""ensure_milestone: create, reuse, keep and dry run against the local forge."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from ghdag.forge import get_forge

from issuesmith.config import get_config, reset_config_cache
from issuesmith.milestone import ensure_milestone


@pytest.fixture
def forge(tmp_config, local_forge_root):
    reset_config_cache()
    return get_forge()


def _title(issue):
    return f"{issue}-{datetime.now(ZoneInfo(get_config().timezone)).strftime('%Y%m%d')}"


def _milestone(forge, issue):
    return forge.issue_get(issue, fields=["milestone"])["milestone"]


def test_creates_and_attaches_milestone(forge):
    issue = forge.issue_create("work", "body")
    title = ensure_milestone(forge, issue, dry_run=False)
    assert title == _title(issue)
    assert _milestone(forge, issue)["title"] == title
    assert [m["title"] for m in forge.milestone_list()] == [title]


def test_reuses_existing_milestone_with_same_title(forge):
    issue = forge.issue_create("work", "body")
    number = forge.milestone_create(_title(issue))
    before = len(forge.milestone_list())
    ensure_milestone(forge, issue, dry_run=False)
    assert _milestone(forge, issue)["number"] == number
    assert len(forge.milestone_list()) == before


def test_keeps_attached_milestone(forge):
    issue = forge.issue_create("work", "body")
    other = forge.milestone_create("other")
    forge.issue_update(issue, milestone=other)
    ensure_milestone(forge, issue, dry_run=False)
    assert _milestone(forge, issue)["number"] == other
    assert len(forge.milestone_list()) == 1


def test_dry_run_changes_nothing(forge):
    issue = forge.issue_create("work", "body")
    ensure_milestone(forge, issue, dry_run=True)
    assert not _milestone(forge, issue)
    assert forge.milestone_list() == []
    forge.milestone_create(_title(issue))
    before = forge.milestone_list()
    ensure_milestone(forge, issue, dry_run=True)
    assert not _milestone(forge, issue)
    assert forge.milestone_list() == before
