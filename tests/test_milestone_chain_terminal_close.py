"""Chain parent closes once every child is terminal; halted chains are reported."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
os.environ.setdefault("ISSUESMITH_CONFIG", str(_REPO_ROOT / BUNDLED))

from issuesmith import milestone as milestone_mod  # noqa: E402
from issuesmith import queue as queue_mod  # noqa: E402
from issuesmith.config import load_config, reset_config_cache  # noqa: E402
from issuesmith.queue_store import QueueStore  # noqa: E402

PARENT = 100


@pytest.fixture
def cfg(pytestconfig, tmp_path, monkeypatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["milestone_chain"] = {"enabled": True, "mode": "auto", "auto_develop": True}
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    config = load_config(path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()

    import issuesmith.config as config_mod

    for mod in (config_mod, milestone_mod, queue_mod):
        monkeypatch.setattr(mod, "get_config", lambda: config)
    monkeypatch.setattr(queue_mod, "get_forge", lambda **k: SimpleNamespace())
    monkeypatch.setattr(milestone_mod, "_candidate_parents", lambda *a, **k: {PARENT})
    return config


@pytest.fixture
def store(tmp_path, cfg):
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    return QueueStore(
        queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock"
    )


class Forge:
    def __init__(self, children: dict[int, tuple[str, str | None]]):
        self.issues = {
            PARENT: {
                "number": PARENT,
                "state": "OPEN",
                "body": "",
                "title": "parent",
                "labels": [
                    {"name": x}
                    for x in (
                        "issuesmith:design-done",
                        "issuesmith:split-done",
                        "scope:milestone",
                    )
                ],
            }
        }
        for num, (state, reason) in children.items():
            self.issues[num] = {
                "number": num,
                "state": state,
                "state_reason": reason,
                "body": "",
                "title": f"t{num}",
                "labels": [],
            }
        self.comments: list[tuple[int, str]] = []
        self.closes: list[tuple[int, str]] = []

    def issue_get(self, num, fields=None):
        return dict(self.issues[num])

    def list_sub_issues(self, num):
        return [dict(v) for k, v in self.issues.items() if k != PARENT]

    def get_issue_comments(self, num):
        return [{"body": body} for n, body in self.comments if n == num]

    def issue_comment(self, num, body):
        self.comments.append((num, body))

    def issue_close(self, num, reason=None):
        self.closes.append((num, reason))


def _run(store, client, cfg):
    store.update_milestone_chain(PARENT, {"stage": "children_validated"})
    milestone_mod.advance_milestone_chains(store, client, cfg)


def _parent_comments(client):
    return [body for n, body in client.comments if n == PARENT]


def test_mixed_children_close_parent_completed(cfg, store):
    client = Forge(
        {
            101: ("CLOSED", "completed"),
            102: ("CLOSED", "completed"),
            103: ("CLOSED", "not_planned"),
        }
    )
    _run(store, client, cfg)
    assert client.closes == [(PARENT, "completed")]
    comments = _parent_comments(client)
    assert len(comments) == 1
    for ref in ("#101", "#102", "#103", "<!-- issuesmith:milestone-chain:all-terminal -->"):
        assert ref in comments[0]
    chain = store.get_milestone_chain(PARENT)
    assert chain["closed_parent"] is True
    assert chain.get("stage") != "halted"


def test_all_not_planned_closes_parent_not_planned(cfg, store):
    client = Forge({101: ("CLOSED", "not_planned"), 102: ("CLOSED", "not_planned")})
    _run(store, client, cfg)
    assert client.closes == [(PARENT, "not_planned")]
    assert "(none)" in _parent_comments(client)[0]
    assert store.get_milestone_chain(PARENT)["closed_parent"] is True


def test_all_merged_keeps_completed_path(cfg, store):
    client = Forge({101: ("CLOSED", "completed"), 102: ("CLOSED", "completed")})
    _run(store, client, cfg)
    assert client.closes == [(PARENT, "completed")]
    comments = _parent_comments(client)
    assert len(comments) == 1
    assert "<!-- issuesmith:milestone-chain:all-done -->" in comments[0]


def _halt(store):
    store.update_milestone_chain(
        PARENT, {"stage": "halted", "halted_reason": "validation failed"}
    )


def _paths(store):
    return {
        "queue_path": store.queue_path,
        "state_path": store.state_path,
        "lock_path": store.lock_path,
    }


def test_queue_status_lists_halted_chain(cfg, store, capsys):
    _halt(store)
    expected = [{"parent": PARENT, "reason": "validation failed"}]
    assert queue_mod.status_payload(**_paths(store))["halted_chains"] == expected
    args = argparse.Namespace(json=False)
    assert queue_mod._cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "parent=#100" in out
    assert "validation failed" in out


def test_queue_doctor_lists_halted_chain(cfg, store, monkeypatch):
    _halt(store)
    monkeypatch.setattr(queue_mod, "_find_untracked_running", lambda *a, **k: [])
    args = argparse.Namespace()
    code, payload = queue_mod._queue_doctor_payload(args)
    assert code == 1
    assert payload["ok"] is False
    assert payload["halted_chain_parents"] == [
        {"parent": PARENT, "reason": "validation failed"}
    ]
