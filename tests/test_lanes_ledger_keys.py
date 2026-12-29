import dataclasses
import json
import re
from types import SimpleNamespace

import pytest

from issuesmith.config import ConfigError
from issuesmith.lanes import LEDGER_KEYS, Ledger, load_ledger


def test_ledger_keys_match_fields():
    assert LEDGER_KEYS == {f.name for f in dataclasses.fields(Ledger)}


def test_readme_ledger_keys_match(pytestconfig):
    readme = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    line = next(x for x in readme.splitlines() if x.startswith("Ledger keys:"))
    body = line[len("Ledger keys:"):].split(". ", 1)[0]
    names = {m.group(1) for item in body.split(",") if (m := re.match(r"\s*`(\w+)`", item))}
    assert names == LEDGER_KEYS


def test_load_ledger_all_keys(tmp_path):
    p = tmp_path / "ledger.yaml"
    p.write_text(
        "lanes:\n  a: [1, 2]\nhold: [3]\nbacklog: [4, 5]\nqueued_stale_minutes: 7\n"
        "api_min_remaining: 99\nreport_since: '2026-01-01'\nhigh: [6]\n"
        "high_labels: [urgent]\nworkflows:\n  other: [9]\ndefault_workflow: issuesmith\n",
        encoding="utf-8",
    )
    led = load_ledger(p)
    assert led.lanes == {"a": [1, 2]}
    assert led.hold == {3}
    assert led.backlog == [4, 5]
    assert led.queued_stale_minutes == 7
    assert led.api_min_remaining == 99
    assert led.report_since == "2026-01-01"
    assert led.high == {6}
    assert led.high_labels == ("urgent",)
    assert led.workflows == {"other": [9]}
    assert led.default_workflow == "issuesmith"


def test_load_ledger_unknown_keys(tmp_path):
    p = tmp_path / "ledger.yaml"
    p.write_text("lanes: {}\nholds: [1]\nextra: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_ledger(p)
    msg = str(ei.value)
    assert str(p) in msg
    assert msg.index("extra") < msg.index("holds")
    assert ei.value.hint


def test_lanes_check_reports_hint(tmp_path, monkeypatch, capsys):
    from issuesmith import cli

    p = tmp_path / "ledger.yaml"
    p.write_text("holds: [1]\n", encoding="utf-8")
    cfg = SimpleNamespace(
        paths=SimpleNamespace(lanes=p),
        api_brake=SimpleNamespace(min_remaining=800),
    )
    monkeypatch.setattr("issuesmith.config.get_config", lambda *a, **k: cfg)
    rc = cli._cmd_lanes(["check", "--json"])
    captured = capsys.readouterr()
    assert rc != 0
    error = json.loads(captured.out)["error"]
    assert error["code"] == "CONFIG_ERROR"
    assert error["hint"]
    assert "Traceback" not in captured.out + captured.err


def test_load_ledger_missing_file_is_not_found(tmp_path):
    path = tmp_path / "nope.yaml"
    with pytest.raises(ConfigError) as info:
        load_ledger(path)
    assert info.value.code == "NOT_FOUND"
    assert str(path) in info.value.message
    assert info.value.hint


def test_load_ledger_non_utf8_raises_config_error(tmp_path):
    path = tmp_path / "ledger.yaml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError) as info:
        load_ledger(path)
    assert str(path) in info.value.message
    assert "UTF-8" in info.value.message
    assert info.value.hint
