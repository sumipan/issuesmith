"""andon.on_raise: command started when an andon is raised."""
from __future__ import annotations

import json
import logging

import pytest
import yaml

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
ANDON_ID = "issuesmith:7:design:0"



def _load(tmp_path, pytestconfig, monkeypatch, on_raise="unset", auto_answer=None):
    from issuesmith.config import reset_config_cache

    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    andon = dict(data.get("andon") or {})
    if on_raise != "unset":
        andon["on_raise"] = on_raise
    if auto_answer is not None:
        andon["auto_answer"] = auto_answer
    data["andon"] = andon
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    return path


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
    from issuesmith.config import reset_config_cache

    yield
    reset_config_cache()


class FakeClient:
    def __init__(self):
        self.comments = []
        self.updates = []

    def get_issue_comments(self, issue):
        return []

    def issue_comment(self, issue, body):
        self.comments.append((issue, body))

    def issue_update(self, issue, **kwargs):
        self.updates.append((issue, kwargs))


def _andon(**kw):
    from issuesmith.andon import AndonRecord

    return AndonRecord(id=ANDON_ID, kind="blocked", issue=7, step="design", summary="s", **kw)


def _rows(path):
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _raise_step(tmp_path):
    from issuesmith.andon import raise_step_andon

    client = FakeClient()
    raise_step_andon(client, _andon(), metrics_path=tmp_path / "metrics.jsonl")
    return client


def _raise_other_ns(tmp_path):
    from issuesmith.andon import raise_andon

    client = FakeClient()
    raise_andon(client, _andon(namespace="other"), metrics_path=tmp_path / "metrics.jsonl")
    return client


def _raise_same_ns(tmp_path, monkeypatch):
    from issuesmith.andon import raise_andon

    calls = []
    monkeypatch.setattr(
        "issuesmith.andon.project_issue", lambda *a, **k: calls.append(a)
    )
    client = FakeClient()
    raise_andon(client, _andon(), metrics_path=tmp_path / "metrics.jsonl")
    assert calls
    return client


class FakePopen:
    calls: list[tuple[list[str], dict]] = []

    def __init__(self, argv, **kwargs):
        type(self).calls.append((list(argv), kwargs))

    def _no_wait(self, *a, **k):
        raise AssertionError("on_raise must not wait for the command")

    wait = communicate = poll = _no_wait


@pytest.fixture
def popen(monkeypatch):
    FakePopen.calls = []
    monkeypatch.setattr("issuesmith.andon.subprocess.Popen", FakePopen)
    return FakePopen


COMMAND = ["notify-tool", "--flag"]


@pytest.mark.parametrize("path_kind", ["step", "other_ns", "same_ns"])
def test_command_started_once_with_env(tmp_path, pytestconfig, monkeypatch, popen, path_kind):
    _load(tmp_path, pytestconfig, monkeypatch, COMMAND)
    if path_kind == "step":
        _raise_step(tmp_path)
    elif path_kind == "other_ns":
        _raise_other_ns(tmp_path)
    else:
        _raise_same_ns(tmp_path, monkeypatch)
    assert len(popen.calls) == 1
    argv, kwargs = popen.calls[0]
    assert argv == COMMAND
    assert kwargs["env"]["ISSUESMITH_ANDON_ID"] == ANDON_ID
    assert kwargs["env"]["ISSUESMITH_ANDON_ISSUE"] == "7"


def test_raise_does_not_block(tmp_path, pytestconfig, monkeypatch, popen):
    _load(tmp_path, pytestconfig, monkeypatch, COMMAND)
    _raise_step(tmp_path)
    assert len(popen.calls) == 1


def test_missing_executable(tmp_path, pytestconfig, monkeypatch, caplog):
    _load(tmp_path, pytestconfig, monkeypatch, [str(tmp_path / "missing")])
    with caplog.at_level(logging.WARNING, logger="issuesmith.andon"):
        client = _raise_other_ns(tmp_path)
    assert client.comments and client.updates
    assert any("on_raise" in r.getMessage() for r in caplog.records)
    rows = _rows(tmp_path / "metrics.jsonl")
    assert [r["event"] for r in rows].count("andon_raised") == 1
    failed = [r for r in rows if r["event"] == "andon_on_raise_failed"]
    assert len(failed) == 1
    row = failed[0]
    assert row["andon_id"] == ANDON_ID and row["issue"] == 7
    assert row["step"] == "design" and row["kind"] == "blocked"
    assert row["error"]


@pytest.mark.parametrize("value", ["unset", None, []])
def test_no_command_no_popen(tmp_path, pytestconfig, monkeypatch, value):
    _load(tmp_path, pytestconfig, monkeypatch, value)
    calls = []
    monkeypatch.setattr("issuesmith.andon.subprocess.Popen", lambda *a, **k: calls.append(a))
    _raise_step(tmp_path)
    assert calls == []


RULE = [{"name": "r", "match": {"rule_id": "tests.failed"}, "action": "rerun"}]


@pytest.mark.parametrize("auto", [None, RULE])
def test_config_loads_tuple(tmp_path, pytestconfig, monkeypatch, auto):
    from issuesmith.config import load_config

    path = _load(tmp_path, pytestconfig, monkeypatch, ["echo", "hi"], auto_answer=auto)
    assert load_config(path).andon.on_raise == ("echo", "hi")


@pytest.mark.parametrize("bad", ["echo", [1], [""]])
def test_config_rejects_bad(tmp_path, pytestconfig, monkeypatch, bad):
    from issuesmith.config import ConfigError, load_config

    path = _load(tmp_path, pytestconfig, monkeypatch, bad)
    with pytest.raises(ConfigError):
        load_config(path)
