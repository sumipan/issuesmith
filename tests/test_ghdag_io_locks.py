"""Lock exclusion and byte-equality checks for the ghdag.io based writers."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
from pathlib import Path

import pytest

from issuesmith import engine
from issuesmith.queue_store import QueueStore


def _try_flock(path: str, queue) -> None:
    with open(path, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            queue.put("blocked")
        else:
            queue.put("acquired")


def _probe(path: Path) -> str:
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    proc = ctx.Process(target=_try_flock, args=(str(path), queue))
    proc.start()
    result = queue.get(timeout=10)
    proc.join(10)
    return result


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "queue.lock",
    )


def test_queue_lock_excludes_other_process(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.lock():
        assert _probe(store.lock_path) == "blocked"
    assert _probe(store.lock_path) == "acquired"


def test_dispatch_lock_excludes_other_process(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.dispatch_lock():
        assert _probe(store.dispatch_lock_path) == "blocked"
    assert _probe(store.dispatch_lock_path) == "acquired"


def test_save_state_writes_exact_bytes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    state = {"schema_version": 1, "revision": 3, "note": "\u65e5\u672c\u8a9e", "blocks": []}
    store._save_state_unlocked(state)
    expected = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    assert store.state_path.read_bytes() == expected.encode("utf-8")


@pytest.fixture
def transient_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "state" / "transient.json"
    real = engine._setting
    monkeypatch.setattr(
        engine,
        "_setting",
        lambda name: path if name == "_GUARDED_TRANSIENT_STATE_FILE" else real(name),
    )
    return path


def test_increment_transient_count(transient_path: Path) -> None:
    assert engine._increment_guarded_transient_count("u", "t") == 1
    assert engine._increment_guarded_transient_count("u", "t") == 2
    data = {"u:t": 2}
    assert transient_path.read_text(encoding="utf-8") == json.dumps(data, indent=2) + "\n"


def test_clear_transient_count_missing_file(transient_path: Path) -> None:
    engine._clear_transient_count("u:t")
    assert not transient_path.exists()
