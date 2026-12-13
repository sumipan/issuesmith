"""Shared helpers for queue-related tests (#9916)."""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith.config import reset_config_cache
from issuesmith.queue_store import QueueStore
from tests.conftest import _write_nexus_config

_NOW = "2026-01-01T12:00:00+00:00"


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )


@pytest.fixture
def nexus_config(monkeypatch, tmp_path):
    """Nexus declaration for modules split out of this file; conftest applies it by module name."""
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
    reset_config_cache()


_VALID_BODY = (
    "```yaml\n"
    "target_repo: example/host\n"
    "base_branch: main\n"
    "allow_paths:\n"
    '  - "tools/**"\n'
    "```\n"
)


class _ProdShapeClient:
    """Fake client matching production GitHubClient contracts.

    - pr_list: normalized PRs WITHOUT body (search filters title/head only)
    - pr_get: includes body
    - api_request: raw open issues (includes PRs with pull_request key)
    - NO list_open_issues_for_queue (that helper does not exist in production)
    """

    def __init__(
        self,
        *,
        issues: dict[int, dict] | None = None,
        open_prs: list[dict] | None = None,
        closed_prs: list[dict] | None = None,
        open_issue_rows: list[dict] | None = None,
    ):
        self.issues = issues or {}
        self.open_prs = open_prs or []
        self.closed_prs = closed_prs or []
        self.open_issue_rows = open_issue_rows
        self.updates: list[tuple] = []
        self.comments: list[tuple] = []
        self.closes: list[int] = []
        self.close_reasons: dict[int, str] = {}
        self.pr_get_calls: list[int] = []
        self.api_request_calls: list[str] = []

    def issue_get(self, number, fields=None):
        data = dict(self.issues[number])
        data.setdefault("number", number)
        return data

    def issue_update(self, number, labels_add=None, labels_remove=None):
        self.updates.append((number, labels_add, labels_remove))

    def issue_comment(self, number, body):
        self.comments.append((number, body))

    def issue_close(self, number, *, reason="completed"):
        self.closes.append(number)
        self.close_reasons[number] = reason

    def get_issue_comments(self, number):
        return []

    def list_issues(self, label, state="open"):
        return []

    def _all_prs(self):
        return list(self.open_prs) + list(self.closed_prs)

    def pr_list(self, *, head=None, state=None, search=None, repo=None, limit=30):
        # Production: search matches title/head only; body is stripped.
        state_u = (state or "open").upper()
        source = self.open_prs if state_u == "OPEN" else self.closed_prs
        if state_u in ("ALL", ""):
            source = self._all_prs()
        items = []
        for pr in source:
            item = {
                "number": pr["number"],
                "title": pr.get("title") or "",
                "state": (pr.get("state") or "OPEN").upper(),
                "url": pr.get("url"),
                "headRefName": pr.get("headRefName") or "",
            }
            # Preserve merge metadata when the fixture provides it (list may omit body).
            for key in ("mergedAt", "merged_at", "merged"):
                if key in pr:
                    item[key] = pr[key]
            if search:
                q = search.lower()
                if q not in item["title"].lower() and q not in item["headRefName"].lower():
                    continue
            items.append(item)
        return items[:limit]

    def pr_get(self, number, *, repo=None):
        self.pr_get_calls.append(number)
        for pr in self._all_prs():
            if pr["number"] == number:
                out = {
                    "number": number,
                    "title": pr.get("title") or "",
                    "body": pr.get("body") or "",
                    "state": (pr.get("state") or "OPEN").upper(),
                    "url": pr.get("url"),
                }
                for key in ("mergedAt", "merged_at", "merged"):
                    if key in pr:
                        out[key] = pr[key]
                return out
        raise RuntimeError(f"PR #{number} not found")

    def api_request(self, path, *, method="GET", fields=None, repo=None, paginate=False):
        self.api_request_calls.append(path)
        if path.startswith("issues"):
            if self.open_issue_rows is not None:
                return list(self.open_issue_rows)
            return [
                {
                    "number": n,
                    "title": d.get("title") or "",
                    "state": (d.get("state") or "open").lower(),
                    "body": d.get("body") or "",
                    "labels": d.get("labels") or [],
                }
                for n, d in self.issues.items()
                if str(d.get("state", "OPEN")).upper() == "OPEN"
            ]
        if path.startswith("pulls/"):
            # Raw pull detail (includes merged_at) — production pr_get strips it.
            try:
                num = int(path.split("/", 1)[1].split("?", 1)[0])
            except ValueError:
                return {}
            for pr in self._all_prs():
                if pr["number"] == num:
                    return {
                        "number": num,
                        "title": pr.get("title") or "",
                        "body": pr.get("body") or "",
                        "state": (pr.get("state") or "closed").lower(),
                        "merged_at": pr.get("merged_at") or pr.get("mergedAt"),
                        "merged": pr.get("merged", bool(pr.get("merged_at") or pr.get("mergedAt"))),
                    }
            return {}
        if path.startswith("pulls"):
            # Raw REST list: filtered by state, keeps body and merged_at.
            source = self.closed_prs if "state=closed" in path else self.open_prs
            return [
                {
                    **pr,
                    "state": (pr.get("state") or "open").lower(),
                    "merged_at": pr.get("merged_at") or pr.get("mergedAt"),
                }
                for pr in source
            ]
        return []
