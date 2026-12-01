"""execute() raises each observe andon once per occurrence (sumipan/nexus#3621)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import Andon, answer_if_open, list_open, raise_andon
from issuesmith.config import get_config, reset_config_cache
from issuesmith.observe.events import (
    ChainHaltedEvent,
    DagTerminatedEvent,
    ForgeUnavailableEvent,
)
from issuesmith.observe.policy import AndonAction, evaluate, execute
from issuesmith.queue_store import QueueStore


class RecordingSink:

    def __init__(self) -> None:
        self.emitted: list = []

    def emit(self, andon) -> None:
        self.emitted.append(andon)

@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> QueueStore:
    cfg_path = tmp_path / 'issuesmith.yaml'
    cfg_path.write_text(yaml.safe_dump({'repo': 'example/repo'}), encoding='utf-8')
    monkeypatch.setenv('ISSUESMITH_CONFIG', str(cfg_path))
    reset_config_cache()
    yield QueueStore(queue_path=tmp_path / 'q.jsonl', state_path=tmp_path / 'state.json', lock_path=tmp_path / 'q.lock')
    reset_config_cache()

@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('GHDAG_FORGE', 'local')
    monkeypatch.setenv('GHDAG_FORGE_ROOT', str(tmp_path / 'forge'))
    return get_forge()

def _halted(parent: int) -> list:
    return evaluate([ChainHaltedEvent(parent=parent, reason='validation failed')], get_config().observe)

def test_andon_id_is_stable_across_changing_summary():
    cfg = get_config().observe
    first = evaluate([ForgeUnavailableEvent(consecutive=3)], cfg)[1]
    later = evaluate([ForgeUnavailableEvent(consecutive=7)], cfg)[1]
    assert isinstance(first, AndonAction) and first.summary != later.summary
    assert first.andon_id == later.andon_id == 'observe:0:forge_unavailable:0'

def test_condition_cleared_then_recurring_is_raised_again(store, client):
    number = client.issue_create('milestone', 'body')
    sink = RecordingSink()
    execute(_halted(number), store, sinks=[sink], client=client)
    execute([], store, sinks=[sink], client=client)
    execute(_halted(number), store, sinks=[sink], client=client)
    assert len(sink.emitted) == 2
    assert len(client.get_issue_comments(number)) == 3

def test_without_client_sink_only_but_still_once(store):
    sink = RecordingSink()
    execute(_halted(42), store, sinks=[sink])
    execute(_halted(42), store, sinks=[sink])
    assert [a.id for a in sink.emitted] == ['observe:42:chain_halted:0']


def _dag_terminated(issue: int) -> list:
    key = f'{issue}:develop:cp1:0'
    return evaluate(
        [DagTerminatedEvent(issue=issue, key=key, phase='develop', failed_step='cp1')],
        get_config().observe,
    )


def test_dag_terminated_raised_once_after_pipeline_andon_closes(store, client):
    """dag_terminated dropped under a pipeline andon is raised once after it closes (#8403)."""
    number = client.issue_create('post pipeline', 'body')
    dag_id = f'observe:{number}:dag_terminated:{number}:develop:cp1:0'
    pipeline = Andon(
        id=f'issuesmith:{number}:cp2:0',
        kind='blocked',
        issue=number,
        step='cp2',
        summary='cp2 failed',
    )
    raise_andon(client, pipeline)
    execute(_dag_terminated(number), store, sinks=[], client=client)
    assert not any(a.id == dag_id for a in list_open(client))

    answer_if_open(client, pipeline.id, 'resolved')
    execute(_dag_terminated(number), store, sinks=[], client=client)
    execute(_dag_terminated(number), store, sinks=[], client=client)
    assert any(a.id == dag_id for a in list_open(client))
    dag_comments = [
        c for c in client.get_issue_comments(number)
        if dag_id in str(c.get('body', '') if isinstance(c, dict) else c)
    ]
    assert len(dag_comments) == 1
