"""The atomic writers produce the exact bytes the earlier hand-rolled code did."""
import json
from dataclasses import asdict

from issuesmith.lanes import save_report_state
from issuesmith.lines.develop.diagnose import _write_input
from issuesmith.observe.main_health import MainHealthState, _write_log, _write_state


def _state():
    return MainHealthState(
        sha="abc123", status="red", reason="\u30c6\u30b9\u30c8\u5931\u6557", failing=("t1", "t2"), checked_at="2026-01-01T00:00:00+00:00"
    )


def test_save_report_state_bytes(tmp_path):
    state = {"since": "2026-01-01", "\u540d\u524d": [1, 2]}
    path = tmp_path / "sub" / "state.json"
    save_report_state(path, state)
    assert path.read_bytes() == (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    assert not list(path.parent.glob("*.tmp"))


def test_write_input_bytes(tmp_path):
    payload = {"b": 1, "a": "\u65e5\u672c\u8a9e", "c": {"d": [1]}}
    path = tmp_path / "in.json"
    _write_input(path, payload)
    assert path.read_bytes() == (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    assert not list(tmp_path.glob("*.tmp"))


def test_write_state_bytes(tmp_path):
    state = _state()
    path = tmp_path / "x" / "health.json"
    _write_state(path, state)
    expected = asdict(state)
    expected["failing"] = list(state.failing)
    assert path.read_bytes() == json.dumps(expected, ensure_ascii=False, indent=2).encode("utf-8")
    assert not list(path.parent.glob("*.tmp"))


def test_write_log_bytes(tmp_path):
    state = _state()
    path = tmp_path / "y" / "main-health.log"
    _write_log(path, state=state, returncode=1, stdout="out é", stderr="err")
    expected = f"# main_health sha={state.sha} exit=1 checked_at={state.checked_at}\nout é\n\nerr"
    assert path.read_bytes() == expected.encode("utf-8")
    assert not list(path.parent.glob("*.tmp"))
