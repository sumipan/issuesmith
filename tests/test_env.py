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
    assert len(names) == len(set(names)) == 11


def test_repair_active():
    assert env.repair_active({}) is False
    assert env.repair_active({env.REPAIR_ACTIVE: ""}) is False
    assert env.repair_active({env.REPAIR_ACTIVE: " "}) is True
    assert env.repair_active({env.REPAIR_ACTIVE: "1"}) is True


def test_redo_accessors():
    assert env.redo_attempt({}) is None
    assert env.redo_attempt({env.REDO_ATTEMPT: ""}) is None
    assert env.redo_attempt({env.REDO_ATTEMPT: "2"}) == "2"
    assert env.redo_reason_path({env.REDO_REASON_PATH: "/r"}) == "/r"
    assert env.redo_reason_path({}) is None
    assert env.redo_previous_result({env.REDO_PREVIOUS_RESULT: "/p"}) == "/p"
    assert env.redo_previous_result({env.REDO_PREVIOUS_RESULT: ""}) is None


def test_scoped_sets_removes_and_restores(monkeypatch: pytest.MonkeyPatch):
    import os

    monkeypatch.setenv("SC_A", "old")
    monkeypatch.setenv("SC_B", "keep")
    monkeypatch.delenv("SC_C", raising=False)
    with env.scoped({"SC_A": "new", "SC_B": None, "SC_C": "c"}):
        assert os.environ["SC_A"] == "new"
        assert "SC_B" not in os.environ
        assert os.environ["SC_C"] == "c"
    assert os.environ["SC_A"] == "old"
    assert os.environ["SC_B"] == "keep"
    assert "SC_C" not in os.environ


def test_scoped_restores_on_error(monkeypatch: pytest.MonkeyPatch):
    import os

    monkeypatch.setenv("SC_A", "old")
    monkeypatch.delenv("SC_C", raising=False)
    with pytest.raises(RuntimeError):
        with env.scoped({"SC_A": "new", "SC_C": "c"}):
            raise RuntimeError
    assert os.environ["SC_A"] == "old"
    assert "SC_C" not in os.environ


def test_snapshot_removes_added_restores_changed(monkeypatch: pytest.MonkeyPatch):
    import os

    monkeypatch.setenv("SN_A", "old")
    monkeypatch.delenv("SN_NEW", raising=False)
    with env.snapshot():
        os.environ["SN_A"] = "changed"
        os.environ["SN_NEW"] = "x"
    assert os.environ["SN_A"] == "old"
    assert "SN_NEW" not in os.environ


def test_snapshot_restores_on_error(monkeypatch: pytest.MonkeyPatch):
    import os

    monkeypatch.setenv("SN_A", "old")
    monkeypatch.delenv("SN_NEW", raising=False)
    with pytest.raises(RuntimeError):
        with env.snapshot():
            os.environ["SN_A"] = "changed"
            os.environ["SN_NEW"] = "x"
            raise RuntimeError
    assert os.environ["SN_A"] == "old"
    assert "SN_NEW" not in os.environ


def test_scoped_empty_is_noop():
    with env.scoped({}):
        pass


def test_read_redo_env_default_and_mapping(monkeypatch: pytest.MonkeyPatch):
    from issuesmith import engine
    from issuesmith.ops import redo_check

    monkeypatch.setenv(env.REDO_ATTEMPT, "3")
    monkeypatch.setenv(env.REDO_REASON_PATH, "/proc/r")
    monkeypatch.delenv(env.REDO_PREVIOUS_RESULT, raising=False)
    for fn in (redo_check.read_redo_env, engine.read_redo_env):
        got = fn()
        assert got is not None and got.attempt == 3
        assert str(got.reason_path) == "/proc/r" and got.previous_result is None
        mapped = fn({env.REDO_ATTEMPT: "1", env.REDO_PREVIOUS_RESULT: "/x"})
        assert mapped is not None and mapped.attempt == 1
        assert mapped.reason_path is None and str(mapped.previous_result) == "/x"
        assert fn({}) is None
