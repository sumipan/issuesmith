from __future__ import annotations

import pytest

from issuesmith import env


def test_config_path():
    assert env.config_path({}) is None
    assert env.config_path({env.CONFIG: "  "}) is None
    assert env.config_path({env.CONFIG: " /a/b.yaml "}) == "/a/b.yaml"


def test_read_only():
    assert env.read_only({}) is False
    assert env.read_only({env.READ_ONLY: "  "}) is False
    assert env.read_only({env.READ_ONLY: "1"}) is True


def test_caller_step():
    assert env.caller_step({}) == ""
    assert env.caller_step({env.CALLER_STEP: "  "}) == ""
    assert env.caller_step({env.CALLER_STEP: " merge "}) == "merge"


def test_task_uuid():
    assert env.task_uuid({}) == ""
    assert env.task_uuid({env.TASK_UUID: "  "}) == ""
    assert env.task_uuid({env.TASK_UUID: " abc "}) == "abc"


def test_timeout_override():
    assert env.timeout_override({}) is None
    assert env.timeout_override({env.TIMEOUT_SEC: ""}) is None
    assert env.timeout_override({env.TIMEOUT_SEC: "12"}) == "12"
    assert env.timeout_override({env.TIMEOUT_SEC: "  "}) == "  "


def test_is_set():
    assert env.is_set("X", {}) is False
    assert env.is_set("X", {"X": "  "}) is False
    assert env.is_set("X", {"X": "1"}) is True


def test_default_reads_os_environ(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(env.TASK_UUID, raising=False)
    assert env.task_uuid() == ""
    monkeypatch.setenv(env.TASK_UUID, " u1 ")
    assert env.task_uuid() == "u1"


def test_env_vars_names_unique():
    names = [v.name for v in env.ENV_VARS]
    assert len(names) == len(set(names)) == 6
