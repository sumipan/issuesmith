"""Public types reject values that no part of the package can handle."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, reset_config_cache
from issuesmith.errors import InvalidValueError
from issuesmith.gate_registry import Violation
from issuesmith.gates import GateEntry, resolve_gate
from issuesmith.queue_store import QueueBlock, QueueStore, QueueValidationError
from issuesmith.repair import evaluate_requires

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


def _v(severity):
    return Violation("r.x", severity, "m", None, False, None)


@pytest.mark.parametrize("sev", ["error", "FAIL", ""])
def test_violation_bad_severity(sev):
    with pytest.raises(InvalidValueError) as ei:
        _v(sev)
    assert "fail" in str(ei.value) and "warn" in str(ei.value)


@pytest.mark.parametrize("sev", ["fail", "warn"])
def test_violation_good_severity(sev):
    assert _v(sev).severity == sev


@pytest.mark.parametrize("kind", ["worktre", ""])
def test_gate_entry_bad_kind(kind):
    with pytest.raises(InvalidValueError) as ei:
        GateEntry(input_kind=kind, build=lambda ctx: None)
    for word in ("issue", "worktree", "artifact"):
        assert word in str(ei.value)


@pytest.mark.parametrize("kind", ["issue", "worktree", "artifact"])
def test_gate_entry_good_kind(kind):
    assert GateEntry(input_kind=kind, build=lambda ctx: None).input_kind == kind


def test_resolve_gate_bad_host_entry(tmp_path, monkeypatch):
    name = "host_gate_bad_kind_mod"
    (tmp_path / f"{name}.py").write_text(
        "from issuesmith.gates import GateEntry\n"
        "GATE = GateEntry(input_kind='worktre', build=lambda ctx: None)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(name, None)
    try:
        with pytest.raises(ConfigError) as ei:
            resolve_gate(f"{name}:GATE")
    finally:
        sys.modules.pop(name, None)
    text = str(ei.value)
    assert f"{name}:GATE" in text
    assert "issue, worktree, artifact" in text


@pytest.fixture
def no_config(monkeypatch):
    def boom():
        raise AssertionError("config must not be read")

    monkeypatch.setattr("issuesmith.queue_store.get_config", boom)


@pytest.mark.parametrize(
    "scope,until",
    [
        ("team:x", None),
        ("phase:", None),
        ("repo:a/b/c", None),
        ("repo:x", None),
        ("all", "tomorrow"),
        ("all", "2999-01-01T00:00:00"),
    ],
)
def test_queue_block_invalid(no_config, scope, until):
    with pytest.raises(QueueValidationError) as ei:
        QueueBlock(scope=scope, kind="k", reason="", until=until, set_by="t")
    assert ei.value.code == "INVALID_VALUE"
    msg = str(ei.value)
    assert "expected" in msg
    if until is None:
        assert "all, phase:<name>, or repo:owner/name" in msg
    else:
        assert "ISO 8601" in msg


@pytest.mark.parametrize("scope", ["all", "phase:anything", "repo:o/n"])
@pytest.mark.parametrize("until", [None, "2999-01-01T00:00:00+00:00"])
def test_queue_block_valid(no_config, scope, until):
    assert QueueBlock(scope=scope, kind="k", reason="", until=until, set_by="t").scope == scope


def test_bad_severity_through_evaluate_requires():
    class Gate:
        def check(self, body, labels):
            return [Violation("bad.r", "eror", "m", None, False, None)]

    result = evaluate_requires({"bad": Gate()}, "", [])
    assert isinstance(result.gate_error, InvalidValueError)
    assert result.gate_error_id == "bad"
    assert result.blocking == []
    assert result.warnings == []


@pytest.fixture
def store(tmp_path, monkeypatch):
    data = yaml.safe_load((_REPO_ROOT / BUNDLED).read_text())
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    data.setdefault("paths", {}).update(
        {
            "queue": str(q),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    yield QueueStore(
        queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock"
    )
    reset_config_cache()


@pytest.mark.parametrize(
    "scope,until", [("team:x", None), ("all", "tomorrow")]
)
def test_stored_invalid_block_becomes_malformed(store, scope, until):
    import json

    raw = json.dumps(
        {"blocks": [{"scope": scope, "kind": "k", "reason": "", "until": until, "set_by": "t"}]}
    ).encode()
    store.state_path.write_bytes(raw)
    blocks = store.snapshot().blocks
    assert len(blocks) == 1
    assert blocks[0].kind == "malformed"
    assert blocks[0].scope == "all"
    assert store.state_path.read_bytes() == raw
