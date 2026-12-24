from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, reset_config_cache
from issuesmith.language import EN, language_pack_from_mapping, load_language_pack

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"

IDS = (
    "closed",
    "already_present",
    "phase_requires_label",
    "phase_excludes_label",
    "missing_yaml",
    "missing_yaml_fence",
    "unsupported_repo",
    "phase_passed_through",
)


@pytest.fixture
def _config(pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "q" / "issuesmith-queue.jsonl"),
        "queue_state": str(tmp_path / "q" / "issuesmith-queue-state.json"),
        "queue_lock": str(tmp_path / "q" / "issuesmith-queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


def test_old_module_gone_new_module_importable() -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("issuesmith.queue_triage")
    from issuesmith.queue_decision import deterministic_decision, label_names

    assert callable(deterministic_decision) and callable(label_names)


def test_message_keys_renamed() -> None:
    keys = {k for k in EN.messages if k.startswith(("queue_decision.", "queue_triage."))}
    assert keys == {f"queue_decision.{i}" for i in IDS}


def test_old_key_in_mapping_raises_with_hint() -> None:
    with pytest.raises(ConfigError) as exc:
        language_pack_from_mapping({"messages": {"queue_triage.closed": "x"}})
    assert "queue_triage.closed" in str(exc.value)
    assert "queue_decision." in str(exc.value)


def test_old_key_in_pack_file_raises_with_hint(tmp_path: Path) -> None:
    p = tmp_path / "pack.yaml"
    p.write_text(yaml.safe_dump({"messages": {"queue_triage.closed": "x"}}))
    with pytest.raises(ConfigError) as exc:
        load_language_pack(p)
    assert "queue_triage.closed" in str(exc.value)
    assert "queue_decision." in str(exc.value)


def test_other_unknown_key_has_no_hint() -> None:
    with pytest.raises(ConfigError) as exc:
        language_pack_from_mapping({"messages": {"other.key": "x"}})
    assert "queue_decision." not in str(exc.value)


def test_closed_issue_comment_text(_config: None) -> None:
    from issuesmith.queue_decision import deterministic_decision
    from issuesmith.queue_store import QueueRequest

    req = QueueRequest(
        request_id="r1",
        issue=42,
        phase="develop",
        source="test",
        actor_kind="human",
        priority="normal",
        requested_at="2026-01-01T00:00:00Z",
        requested_by=("tester",),
    )
    decision = deterministic_decision(req, {"state": "CLOSED", "labels": []}, recorded=None, force=False)
    assert decision.kind == "closed"
    assert decision.comment is True
    assert decision.reason == "issue #42 is CLOSED"
