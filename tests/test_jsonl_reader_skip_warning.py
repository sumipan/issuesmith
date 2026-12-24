import json
import logging
import time

import pytest

ISSUE, HANDLER, UUID, WORKFLOW = 42, "develop", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "issuesmith"
_KEY = f"{WORKFLOW}:{HANDLER}:{ISSUE}"
_ROWS = {
    "dispatch_records": [{"idempotency_key": _KEY, "command": "x"}],
    "exec_step_handlers": [{"idempotency_key": _KEY, "annotations": {"step_name": "implement"}}],
    "handler_records": [{"idempotency_key": _KEY}],
    "iter_exec": [{"idempotency_key": _KEY, "uuid": UUID}],
    "ledger": [{"signature": "sig-a"}],
    "quota_gate": [{"event_type": "github_rate_limit", "remaining": 100, "reset": int(time.time()) + 3600}],
    "find_exec": [{"uuid": UUID}],
    "load_jsonl": [{"status": "failed"}],
    "uuid_map": [{"uuid": UUID, "issue": ISSUE}],
    "latest_gen": [{"idempotency_key": _KEY}],
    "stderr_audit": [{"uuid": UUID, "stderr_path": "task.stderr"}],
}
_CONFIG_READERS = frozenset({"dispatch_records", "exec_step_handlers", "handler_records", "uuid_map", "iter_exec"})


def _bad_line(reader):
    return '{"event":"github_rate_limit", {bad' if reader == "quota_gate" else "{bad"


def _bind_exec(monkeypatch, pytestconfig, path):
    from issuesmith.config import get_config, reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(bundled))
    reset_config_cache()
    object.__setattr__(get_config().paths, "exec_jsonl", path)


def _write(path, rows, bad=None):
    lines = [json.dumps(r) for r in rows]
    path.write_text(("\n".join([lines[0], bad, *lines[1:]] if bad else lines) + "\n"), encoding="utf-8")


def _call(reader, path, tmp_path, monkeypatch, pytestconfig):
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    if reader in _CONFIG_READERS:
        _bind_exec(monkeypatch, pytestconfig, path)
    if reader == "dispatch_records":
        from issuesmith.resume import _dispatch_records_for_handler

        return _dispatch_records_for_handler(HANDLER, ISSUE)
    if reader == "exec_step_handlers":
        from issuesmith.resume import _exec_step_handlers

        return _exec_step_handlers(ISSUE)
    if reader == "handler_records":
        from issuesmith.recovery import _handler_records

        return _handler_records(HANDLER, ISSUE)
    if reader == "iter_exec":
        from issuesmith.queue import _iter_issuesmith_exec_records

        return _iter_issuesmith_exec_records()
    if reader == "ledger":
        from issuesmith.diagnose import _read_ledger_rows

        return _read_ledger_rows(path)
    if reader == "quota_gate":
        from issuesmith.quota_gate import read_github_api_state

        state = read_github_api_state(path)
        return None if state is None else state.remaining
    if reader == "find_exec":
        from issuesmith.metrics_events import _find_exec_row

        return _find_exec_row(path, UUID)
    if reader == "load_jsonl":
        from issuesmith.metrics_rework import load_jsonl

        return load_jsonl(path)
    if reader == "uuid_map":
        from issuesmith.convert_to_milestone import _uuid_issue_map

        return _uuid_issue_map()
    if reader == "latest_gen":
        from issuesmith.lines.develop.diagnose import _latest_generation_rows

        return _latest_generation_rows(path, issue=ISSUE, workflow=WORKFLOW)
    if reader == "stderr_audit":
        (jobs / "task.stderr").write_text("e\n", encoding="utf-8")
        from issuesmith.lines.develop.diagnose import _stderr_from_audit

        return _stderr_from_audit(path, uuid_val=UUID, jobs_dir=jobs)
    raise AssertionError(reader)


@pytest.mark.parametrize("reader", list(_ROWS))
def test_unparseable_lines_warn_once(reader, tmp_path, monkeypatch, caplog, pytestconfig):
    clean, broken = tmp_path / "c.jsonl", tmp_path / "b.jsonl"
    rows = _ROWS[reader]
    _write(clean, rows)
    _write(broken, rows, bad=_bad_line(reader))
    with caplog.at_level(logging.WARNING, logger="issuesmith"):
        expected = _call(reader, clean, tmp_path, monkeypatch, pytestconfig)
        assert expected
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]
        actual = _call(reader, broken, tmp_path, monkeypatch, pytestconfig)
    assert actual == expected
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "1" in warnings[0].getMessage() and str(broken) in warnings[0].getMessage()

@pytest.mark.parametrize("reader", [r for r in _ROWS if r != "quota_gate"])
def test_non_object_line_warns_once(reader, tmp_path, monkeypatch, caplog, pytestconfig):
    clean, broken = tmp_path / "c.jsonl", tmp_path / "b.jsonl"
    rows = _ROWS[reader]
    _write(clean, rows)
    _write(broken, rows, bad="[1]")
    with caplog.at_level(logging.WARNING):
        expected = _call(reader, clean, tmp_path, monkeypatch, pytestconfig)
        assert expected
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]
        actual = _call(reader, broken, tmp_path, monkeypatch, pytestconfig)
    assert actual == expected
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "1" in warnings[0].getMessage() and str(broken) in warnings[0].getMessage()
