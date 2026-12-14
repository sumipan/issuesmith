"""Queue-owned phase chaining after in_flight phase completion (#5746)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from issuesmith.config import ConfigError, load_config, reset_config_cache
from issuesmith.queue_store import QueueStore
from tests._queue_helpers import _ProdShapeClient
from tests.conftest import NEXUS_TEST_PHASES

_FIXED_NOW = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
_NOW = _FIXED_NOW.isoformat()
_JST = ZoneInfo("Asia/Tokyo")

_MIGRATE_PHASE = {
    "name": "migrate",
    "role": "implementation",
    "entry_step": "mg1",
    "handler": "migrate",
    "steps": ["mg1"],
    "writes_files": False,
    "preconditions": ["scope:migration"],
    "advance_when": ["deps_terminal"],
}

_CHAIN_PHASES = []
for ph in NEXUS_TEST_PHASES:
    item = dict(ph)
    _CHAIN_PHASES.append(item)
    if item["name"] == "develop":
        _CHAIN_PHASES.append(_MIGRATE_PHASE)


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


def test_unknown_pins_landed_predicate_is_config_error(tmp_path, monkeypatch):
    """Refs sumipan/issuesmith#8028."""
    phases = [
        {
            "name": "develop",
            "role": "implementation",
            "entry_step": "cp2",
            "handler": "impl",
            "advance_when": ["pins_landed"],
        }
    ]
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/host", "phases": phases}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match="unknown predicate 'pins_landed'"):
        load_config()


@pytest.fixture
def issuesmith_config(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    payload = {
        "repo": "example/host",
        "label_namespace": "issuesmith",
        "timezone": "Asia/Tokyo",
        "supported_repos": ["example/host", "sumipan/issuesmith"],
        "phases": _CHAIN_PHASES,
        "terminal_labels": ["issuesmith:merge-done", "bump:done"],
        "terminal_without_merge": [
            "rejected",
            "superseded",
            "sub-ready",
            "sub-done",
        ],
        "paths": {
            "queue": "jobs/issuesmith-queue.jsonl",
            "queue_state": "logs/issuesmith-queue-state.json",
            "queue_lock": "logs/issuesmith-queue.lock",
            "seed": "configs/night-queue.yaml",
            "night_state": "logs/night-queue-state.json",
            "exec_jsonl": "jobs/exec.jsonl",
            "done_dir": "jobs/done",
            "quota_state": "jobs/quota-gate.json",
            "metrics": "jobs/metrics.jsonl",
            "worktrees_dir": ".claude/worktrees",
            "external_dir": ".claude/external",
            "workflow": "workflows/issuesmith.yml",
            "template_dir": "workflows/issuesmith",
            "engine_state": ".pipeline-state/issuesmith-engine.yml",
        },
        "engines": {
            "design": {
                "heavy": [["claude", "claude-sonnet-4-6"], ["codex", "gpt-5.6-sol"]],
                "timeout_sec": 1800,
            },
            "implementation": {
                "heavy": [["claude", "claude-sonnet-4-6"], ["cursor", "auto"]],
                "timeout_sec": 3600,
            },
        },
        "concurrency": {"default": 1, "per_engine": {"claude": 2, "cursor": 2, "codex": 2}},
    }
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield cfg_path
    reset_config_cache()


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )


def _patch_paths(tmp_path: Path, monkeypatch, issuesmith_config):
    from issuesmith import config as cfgmod
    from issuesmith import queue as qmod
    from issuesmith import queue_store as qstore

    cfg = load_config(issuesmith_config)
    done_dir = tmp_path / "jobs" / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    exec_path.parent.mkdir(parents=True, exist_ok=True)
    exec_path.write_text("", encoding="utf-8")
    engine_state = tmp_path / ".pipeline-state" / "issuesmith-engine.yml"
    engine_state.parent.mkdir(parents=True, exist_ok=True)
    engine_state.write_text(
        yaml.safe_dump(
            {"design": {"engine": "claude"}, "implementation": {"engine": "cursor"}}
        ),
        encoding="utf-8",
    )
    new_paths = cfgmod.PathsConfig(
        queue=tmp_path / "queue.jsonl",
        queue_state=tmp_path / "state.json",
        queue_lock=tmp_path / "lock",
        seed=tmp_path / "seed.yaml",
        night_state=tmp_path / "night.json",
        exec_jsonl=exec_path,
        done_dir=done_dir,
        quota_state=tmp_path / "quota.json",
        metrics=tmp_path / "metrics.jsonl",
        worktrees_dir=tmp_path / "wt",
        external_dir=tmp_path / "ext",
        workflow=tmp_path / "wf.yml",
        template_dir=tmp_path / "tpl",
        engine_state=engine_state,
    )
    patched_cfg = cfgmod.IssuesmithConfig(
        repo=cfg.repo,
        label_namespace=cfg.label_namespace,
        timezone=cfg.timezone,
        supported_repos=cfg.supported_repos,
        root=tmp_path,
        paths=new_paths,
        engines=cfg.engines,
        concurrency=cfg.concurrency,
        phases=cfg.phases,
        terminal_labels=cfg.terminal_labels,
        terminal_without_merge=cfg.terminal_without_merge,
    )
    monkeypatch.setattr(cfgmod, "get_config", lambda: patched_cfg)
    monkeypatch.setattr(qmod, "_cfg", patched_cfg)
    monkeypatch.setattr(qmod, "DONE_DIR", done_dir)
    monkeypatch.setattr(qmod, "EXEC_PATH", exec_path)
    monkeypatch.setattr(qstore, "_cfg", patched_cfg)


class _Client:
    def __init__(self, issues: dict[int, dict]):
        self.issues = issues

    def issue_get(self, number, fields=None):
        row = dict(self.issues[number])
        if fields:
            return {k: row.get(k) for k in fields if k in row or k == "number"}
        return row


class _FailOnceClient(_Client):
    def __init__(self, issues: dict[int, dict]):
        super().__init__(issues)
        self.calls = 0

    def issue_get(self, number, fields=None):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("temporary fetch failure")
        return super().issue_get(number, fields=fields)


def _chain_issue_body() -> str:
    return (
        "```yaml\n"
        "target_repo: example/host\n"
        "base_branch: main\n"
        "allow_paths:\n"
        '  - "src/**"\n'
        "```\n"
    )


class TestResolveNextPhase:
    def test_normal_issue_skips_sub_and_migrate(self, issuesmith_config):
        from issuesmith.config import get_config
        from issuesmith.projection import issue_progress

        labels = {"issuesmith:draft-done"}
        progress = issue_progress(labels, None, get_config())
        assert progress.next_phase(after="draft") == "develop"
        assert progress.next_phase(after="develop") == "merge"
        assert progress.next_phase(after="merge") is None

    def test_migration_issue_includes_migrate(self, issuesmith_config):
        from issuesmith.config import get_config
        from issuesmith.projection import issue_progress

        labels = {"issuesmith:draft-done", "scope:migration"}
        progress = issue_progress(labels, None, get_config())
        assert progress.next_phase(after="develop") == "migrate"
        assert progress.next_phase(after="migrate") == "merge"

    def test_milestone_parent_skips_develop(self, issuesmith_config):
        from issuesmith.config import get_config
        from issuesmith.projection import issue_progress

        labels = {"issuesmith:draft-done", "scope:milestone"}
        progress = issue_progress(labels, None, get_config())
        assert progress.next_phase(after="draft") == "sub"


class TestQueueChainEnqueue:
    def test_queue_chain_inherits_raised_priority(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        """Refs sumipan/nexus#9057."""
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        draft = store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="normal",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["bob"],
            requested_at=_NOW,
        )
        store.complete(draft.request_id, "dispatched")
        entry = {
            "issue": 42,
            "phase": "draft",
            "engine": "claude",
            "role": "design",
        }
        issue = {
            "state": "OPEN",
            "labels": [{"name": "issuesmith:draft-done"}],
            "body": _chain_issue_body(),
        }
        snap = store.snapshot()
        result = qmod._try_enqueue_queue_chain(store, entry, snap, issue, None)
        assert result is not None
        chained = store.effective_request(store.snapshot(), result.request_id)
        assert chained is not None
        assert chained.phase == "develop"
        assert chained.priority == "high"

    def test_queue_chain_keeps_high_priority(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        """Refs sumipan/nexus#9057."""
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        draft = store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        store.complete(draft.request_id, "dispatched")
        entry = {
            "issue": 42,
            "phase": "draft",
            "engine": "claude",
            "role": "design",
        }
        issue = {
            "state": "OPEN",
            "labels": [{"name": "issuesmith:draft-done"}],
            "body": _chain_issue_body(),
        }
        snap = store.snapshot()
        result = qmod._try_enqueue_queue_chain(store, entry, snap, issue, None)
        assert result is not None
        chained = store.effective_request(store.snapshot(), result.request_id)
        assert chained is not None
        assert chained.priority == "high"

    def test_fetch_failure_keeps_design_slot_until_successor_is_enqueued(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        store.complete(
            store.enqueue(
                issue=42,
                phase="draft",
                source="skill",
                actor_kind="human",
                priority="high",
                requested_by=["alice"],
                requested_at=_NOW,
            ).request_id,
            "dispatched",
        )
        store.add_in_flight(42, "claude", role="design", phase="draft")
        client = _FailOnceClient(
            {
                42: {
                    "state": "OPEN",
                    "labels": [{"name": "issuesmith:draft-done"}],
                    "body": _chain_issue_body(),
                }
            }
        )

        qmod._release_finished_in_flight(store, client, [])
        snap = store.snapshot()
        assert snap.in_flight
        assert not [req for req in snap.requests.values() if req.phase == "develop"]

        qmod._release_finished_in_flight(store, client, [])
        snap = store.snapshot()
        assert not snap.in_flight
        assert len([req for req in snap.requests.values() if req.phase == "develop"]) == 1

    def test_milestone_parent_does_not_chain(self, tmp_path, monkeypatch, issuesmith_config):
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        store.add_in_flight(100, "claude", role="design", phase="draft")
        client = _Client(
            {
                100: {
                    "state": "OPEN",
                    "labels": [
                        {"name": "scope:milestone"},
                        {"name": "issuesmith:draft-done"},
                    ],
                    "body": _chain_issue_body(),
                }
            }
        )
        qmod._release_finished_in_flight(store, client, [])
        chained = [
            req
            for req in store.snapshot().requests.values()
            if req.source == "queue-chain"
        ]
        assert chained == []

    def test_in_flight_record_draft_done_chains_develop_without_labels(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        """Refs #9446 AC5 — queue chain uses the phase record when the Issue has no labels."""
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        store.set_issue_phases(42, {"draft": "done"})
        store.add_in_flight(42, "claude", role="design", phase="draft")
        client = _Client(
            {
                42: {
                    "state": "OPEN",
                    "labels": [],
                    "body": _chain_issue_body(),
                }
            }
        )
        qmod._release_finished_in_flight(store, client, [])
        chained = [
            req
            for req in store.snapshot().requests.values()
            if req.phase == "develop" and req.source == "queue-chain"
        ]
        assert len(chained) == 1

    def test_rejected_terminal_record_draft_done_does_not_chain_develop(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        """refs #9446 AC13 — rejected terminal blocks develop enqueue from phase record."""
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod
        from issuesmith.config import get_config

        store = _store(tmp_path)
        store.set_issue_phases(42, {"draft": "done"})
        store.add_in_flight(42, "claude", role="design", phase="draft")
        ns = get_config().label_namespace
        client = _Client(
            {
                42: {
                    "state": "OPEN",
                    "labels": [{"name": f"{ns}:rejected"}],
                    "body": _chain_issue_body(),
                }
            }
        )
        qmod._release_finished_in_flight(store, client, [])
        chained = [
            req
            for req in store.snapshot().requests.values()
            if req.phase == "develop" and req.source == "queue-chain"
        ]
        assert chained == []

    def test_terminal_issue_does_not_chain(self, tmp_path, monkeypatch, issuesmith_config):
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        store.add_in_flight(42, "cursor", role="implementation", phase="develop")
        client = _Client(
            {
                42: {
                    "state": "OPEN",
                    "labels": [
                        {"name": "issuesmith:draft-done"},
                        {"name": "issuesmith:develop-done"},
                        {"name": "issuesmith:merge-done"},
                    ],
                    "body": _chain_issue_body(),
                }
            }
        )
        qmod._release_finished_in_flight(store, client, [])
        assert not [
            req
            for req in store.snapshot().requests.values()
            if req.source == "queue-chain"
        ]

    def test_develop_done_chains_merge_keeps_impl_in_flight(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        store.add_in_flight(42, "cursor", role="implementation", phase="develop")
        client = _Client(
            {
                42: {
                    "state": "OPEN",
                    "labels": [
                        {"name": "issuesmith:draft-done"},
                        {"name": "issuesmith:develop-done"},
                    ],
                    "body": _chain_issue_body(),
                }
            }
        )
        qmod._release_finished_in_flight(store, client, [])
        snap = store.snapshot()
        merge = [req for req in snap.requests.values() if req.phase == "merge"]
        assert len(merge) == 1
        assert merge[0].source == "queue-chain"
        assert {e["issue"] for e in snap.in_flight} == {42}

_LIB_A = "owner/lib-a"
_HOST_X = "owner/host-x"


def _pass_through_phases():
    phases = []
    for ph in NEXUS_TEST_PHASES:
        item = dict(ph)
        if item["name"] == "draft":
            item["repos"] = [_LIB_A]
        phases.append(item)
    return phases


def _target_body(target_repo: str, *, allow_paths: bool = True) -> str:
    lines = [
        "```yaml",
        f"target_repo: {target_repo}",
        "base_branch: main",
    ]
    if allow_paths:
        lines.extend(['allow_paths:', '  - "src/**"'])
    lines.extend(["```", ""])
    return "\n".join(lines)


@pytest.fixture
def pass_through_config(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    payload = {
        "repo": "example/host",
        "label_namespace": "issuesmith",
        "timezone": "Asia/Tokyo",
        "supported_repos": [
            "example/host",
            "sumipan/issuesmith",
            _LIB_A,
            _HOST_X,
        ],
        "phases": _pass_through_phases(),
        "terminal_labels": ["issuesmith:merge-done", "bump:done"],
        "terminal_without_merge": [
            "rejected",
            "superseded",
            "sub-ready",
            "sub-done",
        ],
        "paths": {
            "queue": "jobs/issuesmith-queue.jsonl",
            "queue_state": "logs/issuesmith-queue-state.json",
            "queue_lock": "logs/issuesmith-queue.lock",
            "seed": "configs/night-queue.yaml",
            "night_state": "logs/night-queue-state.json",
            "exec_jsonl": "jobs/exec.jsonl",
            "done_dir": "jobs/done",
            "quota_state": "jobs/quota-gate.json",
            "metrics": "jobs/metrics.jsonl",
            "worktrees_dir": ".claude/worktrees",
            "external_dir": ".claude/external",
            "workflow": "workflows/issuesmith.yml",
            "template_dir": "workflows/issuesmith",
            "engine_state": ".pipeline-state/issuesmith-engine.yml",
        },
        "engines": {
            "design": {
                "heavy": [["claude", "claude-sonnet-4-6"]],
                "timeout_sec": 1800,
            },
            "implementation": {
                "heavy": [["claude", "claude-sonnet-4-6"]],
                "timeout_sec": 3600,
            },
        },
        "concurrency": {"default": 1, "per_engine": {"claude": 2}},
    }
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield cfg_path
    reset_config_cache()


def _tracking_client(client):
    original_update = client.issue_update

    def tracking_update(number, labels_add=None, labels_remove=None):
        original_update(number, labels_add=labels_add, labels_remove=labels_remove)
        row = client.issues.setdefault(number, {"labels": []})
        labels = list(row.get("labels") or [])
        remove = set(labels_remove or [])
        labels = [
            lab
            for lab in labels
            if (lab.get("name") if isinstance(lab, dict) else lab) not in remove
        ]
        for lab in labels_add or []:
            if not any(
                (existing.get("name") if isinstance(existing, dict) else existing) == lab
                for existing in labels
            ):
                labels.append({"name": lab})
        row["labels"] = labels

    client.issue_update = tracking_update  # type: ignore[method-assign]
    return client


class TestPhasePassThrough:
    def test_pass_through_skips_phase_and_chains_next(
        self, tmp_path, monkeypatch, pass_through_config
    ):
        """refs sumipan/nexus#8223."""
        from issuesmith import queue as qmod

        _patch_paths(tmp_path, monkeypatch, pass_through_config)
        store = _store(tmp_path)
        body = _target_body(_HOST_X)
        req = store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        client = _tracking_client(
            _ProdShapeClient(
                issues={
                    42: {
                        "state": "OPEN",
                        "title": "t",
                        "body": body,
                        "labels": [],
                    }
                }
            )
        )
        monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
        qmod.dispatch_one(client=client, store=store, skip_seed=True)
        snap = store.snapshot()
        assert snap.in_flight == []
        assert not any(
            lab == "issuesmith:draft-ready"
            for _, adds, _ in client.updates
            for lab in (adds or [])
        )
        assert any(
            lab == "issuesmith:draft-done"
            for _, adds, _ in client.updates
            for lab in (adds or [])
        )
        assert (snap.request_meta.get(req.request_id) or {}).get("outcome") == "passed_through"
        develop = [
            r
            for r in snap.requests.values()
            if r.phase == "develop" and r.source == "queue-chain"
        ]
        assert len(develop) == 1

    def test_listed_target_repo_dispatches_phase(
        self, tmp_path, monkeypatch, pass_through_config
    ):
        """refs sumipan/nexus#8223."""
        from datetime import datetime

        from issuesmith import queue as qmod

        _patch_paths(tmp_path, monkeypatch, pass_through_config)
        store = _store(tmp_path)
        body = _target_body(_LIB_A)
        client = _tracking_client(
            _ProdShapeClient(
                issues={
                    42: {
                        "state": "OPEN",
                        "title": "t",
                        "body": body,
                        "labels": [],
                    }
                },
                open_issue_rows=[
                    {
                        "number": 42,
                        "title": "t",
                        "state": "open",
                        "body": body,
                        "labels": [],
                    }
                ],
            )
        )
        store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
        monkeypatch.setattr(qmod, "_pipeline_idle_enough", lambda idle, now: True)
        monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])
        monkeypatch.setattr(qmod, "_handler_key_consumed", lambda handler, issue: False)
        monkeypatch.setattr(
            qmod, "_trigger_ghdag_redispatch", lambda issue, handler, reason: 0
        )
        now = datetime(2026, 9, 5, 12, 0, tzinfo=_JST)
        qmod.dispatch_one(now=now, client=client, store=store, skip_seed=True)
        assert store.snapshot().in_flight
        assert any(
            lab == "issuesmith:draft-ready"
            for _, adds, _ in client.updates
            for lab in (adds or [])
        )

    def test_missing_target_repo_dispatches_phase(
        self, tmp_path, monkeypatch, pass_through_config
    ):
        """refs sumipan/nexus#8223."""
        from datetime import datetime

        from issuesmith import queue as qmod

        _patch_paths(tmp_path, monkeypatch, pass_through_config)
        store = _store(tmp_path)
        body = "```yaml\nbase_branch: main\nallow_paths:\n  - \"src/**\"\n```\n"
        client = _tracking_client(
            _ProdShapeClient(
                issues={
                    42: {
                        "state": "OPEN",
                        "title": "t",
                        "body": body,
                        "labels": [],
                    }
                },
                open_issue_rows=[
                    {
                        "number": 42,
                        "title": "t",
                        "state": "open",
                        "body": body,
                        "labels": [],
                    }
                ],
            )
        )
        store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
        monkeypatch.setattr(qmod, "_pipeline_idle_enough", lambda idle, now: True)
        monkeypatch.setattr(qmod, "_required_engines_paused", lambda *a, **k: [])
        monkeypatch.setattr(qmod, "_handler_key_consumed", lambda handler, issue: False)
        monkeypatch.setattr(
            qmod, "_trigger_ghdag_redispatch", lambda issue, handler, reason: 0
        )
        now = datetime(2026, 9, 5, 12, 0, tzinfo=_JST)
        qmod.dispatch_one(now=now, client=client, store=store, skip_seed=True)
        assert any(
            lab == "issuesmith:draft-ready"
            for _, adds, _ in client.updates
            for lab in (adds or [])
        )
        outcomes = {
            (store.snapshot().request_meta.get(rid) or {}).get("outcome")
            for rid in store.snapshot().requests
        }
        assert "passed_through" not in outcomes

    def test_pass_through_comment_once_over_two_ticks(
        self, tmp_path, monkeypatch, pass_through_config
    ):
        """refs sumipan/nexus#8223."""
        from issuesmith import queue as qmod
        from issuesmith.queue_triage import comment_marker

        _patch_paths(tmp_path, monkeypatch, pass_through_config)
        store = _store(tmp_path)
        body = _target_body(_HOST_X)
        req = store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        client = _tracking_client(
            _ProdShapeClient(
                issues={
                    42: {
                        "state": "OPEN",
                        "title": "t",
                        "body": body,
                        "labels": [],
                    }
                }
            )
        )
        marker = comment_marker(req.request_id, "passed_through")

        def get_comments(number):
            return [{"body": body} for _, body in client.comments if marker in body]

        client.get_issue_comments = get_comments  # type: ignore[method-assign]
        monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
        for _ in range(2):
            qmod.dispatch_one(client=client, store=store, skip_seed=True)
        passed_comments = [body for _, body in client.comments if marker in body]
        assert len(passed_comments) == 1

    def test_missing_yaml_rejected_when_design_passed_through(
        self, tmp_path, monkeypatch, pass_through_config
    ):
        """refs sumipan/nexus#8223."""
        from issuesmith import queue as qmod

        _patch_paths(tmp_path, monkeypatch, pass_through_config)
        store = _store(tmp_path)
        body = _target_body(_HOST_X, allow_paths=False)
        client = _tracking_client(
            _ProdShapeClient(
                issues={
                    42: {
                        "state": "OPEN",
                        "title": "t",
                        "body": body,
                        "labels": [{"name": "issuesmith:draft-done"}],
                    }
                }
            )
        )
        req = store.enqueue(
            issue=42,
            phase="develop",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        monkeypatch.setattr(qmod, "advance_milestone_chains", lambda *a, **k: None)
        qmod.dispatch_one(client=client, store=store, skip_seed=True)
        snap = store.snapshot()
        assert (snap.request_meta.get(req.request_id) or {}).get("outcome") == "rejected"
        assert not [
            r
            for r in snap.requests.values()
            if r.issue == 42 and r.phase == "draft"
        ]


class TestWaitingDepsQueueChain:
    def test_queue_chain_request_parked_and_restored_chains_once(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        """Refs sumipan/nexus#9258 AC13."""

        from issuesmith.queue_store import waiting_deps_transition

        _patch_paths(tmp_path, monkeypatch, issuesmith_config)
        from issuesmith import queue as qmod

        store = _store(tmp_path)
        draft = store.enqueue(
            issue=42,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="high",
            requested_by=["alice"],
            requested_at=_NOW,
        )
        store.complete(draft.request_id, "dispatched")
        store.add_in_flight(42, "claude", role="design", phase="draft")
        chain = store.enqueue(
            issue=42,
            phase="develop",
            source="queue-chain",
            actor_kind="automation",
            priority="high",
            requested_by=["queue-chain"],
            requested_at=_NOW,
        )
        store.apply_waiting_deps(
            waiting_deps_transition(
                store.snapshot(), {chain.request_id: True}, now=_FIXED_NOW
            )
        )
        client = _Client(
            {
                42: {
                    "state": "OPEN",
                    "labels": [{"name": "issuesmith:draft-done"}],
                    "body": _chain_issue_body(),
                }
            }
        )
        for _ in range(2):
            qmod._release_finished_in_flight(store, client, [])
        develop_requests = [
            req
            for req in store.snapshot().requests.values()
            if req.phase == "develop" and req.source == "queue-chain"
        ]
        assert len(develop_requests) == 1

        store.apply_waiting_deps(
            waiting_deps_transition(store.snapshot(), {chain.request_id: False}, now=_FIXED_NOW)
        )
        store.complete(chain.request_id, "dispatched")
        store.add_in_flight(42, "cursor", role="implementation", phase="develop")
        client.issues[42]["labels"] = [
            {"name": "issuesmith:draft-done"},
            {"name": "issuesmith:develop-done"},
        ]
        for _ in range(2):
            qmod._release_finished_in_flight(store, client, [])
        merge_requests = [
            req
            for req in store.snapshot().requests.values()
            if req.phase == "merge" and req.source == "queue-chain"
        ]
        assert len(merge_requests) == 1


class TestTerminalLabelsUseNamespace:
    def test_rejected_uses_label_namespace(
        self, tmp_path, monkeypatch, issuesmith_config
    ):
        from issuesmith import queue as qmod

        cfg_path = issuesmith_config
        payload = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        payload["label_namespace"] = "acme"
        cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        reset_config_cache()
        _patch_paths(tmp_path, monkeypatch, cfg_path)

        store = _store(tmp_path)
        req = store.enqueue(
            issue=7,
            phase="draft",
            source="skill",
            actor_kind="human",
            priority="normal",
            requested_by=["alice"],
            requested_at=_NOW,
        )

        class _TrackingClient(_Client):
            def __init__(self):
                super().__init__({7: {"state": "OPEN", "labels": []}})
                self.updates: list[tuple] = []

            def issue_update(self, number, labels_add=None, labels_remove=None):
                self.updates.append((number, labels_add, labels_remove))

        client = _TrackingClient()
        qmod._apply_terminal(
            store,
            client,
            req.request_id,
            7,
            "rejected",
            "missing label",
            add_rejected_label=True,
            comment=False,
        )
        assert "acme:rejected" in (client.updates[0][1] or [])
        reset_config_cache()


