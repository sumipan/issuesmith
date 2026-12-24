from __future__ import annotations

import pytest

from issuesmith.config import ConfigError
from issuesmith.lanes import Ledger, load_ledger


def _load(tmp_path, text, **kw):
    p = tmp_path / "ledger.yaml"
    p.write_text(text, encoding="utf-8")
    return load_ledger(p, **kw)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("hold: [x]", "hold[0]"),
        ("backlog: [1, x]", "backlog[1]"),
        ("high: [x]", "high[0]"),
        ("lanes: {a: [1, x]}", "lanes.a"),
        ("queued_stale_minutes: x", "queued_stale_minutes"),
        ("api_min_remaining: x", "api_min_remaining"),
        ("hold: [true]", "hold[0]"),
        ("hold: [1.5]", "hold[0]"),
        ("lanes: [1, 2]", "lanes"),
        ("lanes: 5", "lanes"),
        ("lanes: {a: 5}", "lanes.a"),
        ("lanes: {a: \"1\"}", "lanes.a"),
        ("hold: 5", "hold"),
    ],
)
def test_bad_values(tmp_path, text, expected):
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, text)
    assert expected in str(exc.value)


def test_broken_yaml(tmp_path):
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, "lanes: [1, 2")
    assert str(tmp_path / "ledger.yaml") in str(exc.value)


def test_numeric_strings(tmp_path):
    text = (
        'lanes: {a: ["1", 2]}\nhold: ["3"]\nbacklog: [" 4 ", 5]\nhigh: ["6"]\n'
        'queued_stale_minutes: "7"\napi_min_remaining: "-1"\n'
    )
    assert _load(tmp_path, text) == Ledger(
        lanes={"a": [1, 2]},
        hold={3},
        backlog=[4, 5],
        high={6},
        queued_stale_minutes=7,
        api_min_remaining=-1,
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{}",
        "lanes:\nhold:\nbacklog:\nhigh:\nqueued_stale_minutes:\napi_min_remaining:\n",
    ],
)
def test_empty_and_nulls(tmp_path, text):
    assert _load(tmp_path, text, default_api_min=777) == Ledger(
        lanes={}, queued_stale_minutes=30, api_min_remaining=777
    )


def test_null_lane_is_absent(tmp_path):
    assert _load(tmp_path, "lanes: {a: null}").lanes == {}
