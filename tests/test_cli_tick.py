"""``tick --all``: one pass over the current line and every ``line_configs`` line."""

from __future__ import annotations

import pytest
import yaml

from issuesmith import env
from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import reset_config_cache
from issuesmith.ops import tick
from issuesmith.ops.tick import STEPS, collect_lines, run_pass


@pytest.fixture
def lines(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.delenv("ISSUESMITH_READ_ONLY", raising=False)
    base = yaml.safe_load(tmp_config.read_text())
    base.get("paths", {}).pop("lanes", None)
    second = tmp_path / "second.yaml"
    second.write_text(yaml.safe_dump(base))
    base["line_configs"] = {"second": str(second)}
    tmp_config.write_text(yaml.safe_dump(base))
    reset_config_cache()
    return tmp_config, second


class Recorder:
    def __init__(self, code=0, fail_for=None):
        self.calls = []
        self.code = code
        self.fail_for = fail_for

    def __call__(self, path, args):
        self.calls.append((path, tuple(args)))
        if self.fail_for is None or path == self.fail_for:
            return self.code
        return 0


def _steps(lanes):
    return [s for s in STEPS if lanes or s != ("lanes", "check", "--apply")]


def test_all_success_runs_steps_in_order(lines):
    cur, second = lines
    rec = Recorder()
    assert run_pass(rec) == 0
    paths = [p for p, _ in rec.calls]
    assert set(paths) == {cur.resolve(), second.resolve()}
    expected = _steps(False)
    assert rec.calls == [(cur.resolve(), s) for s in expected] + [
        (second.resolve(), s) for s in expected
    ]
    assert all(p.is_absolute() for p in paths)


def test_failures_do_not_stop_pass(lines, capsys):
    cur, second = lines
    rec = Recorder(code=1, fail_for=cur.resolve())
    assert run_pass(rec) == 1
    assert [a for p, a in rec.calls if p == second.resolve()]
    err = capsys.readouterr().err
    name = collect_lines()[0].name
    assert f"tick: {name}: queue tick failed (exit 1)" in err
    assert err.count("failed (exit 1)") == len([c for c in rec.calls if c[0] == cur.resolve()])


def test_invalid_yaml_line_is_failed(lines, capsys):
    cur, second = lines
    second.write_text("a: [unclosed\n")
    rec = Recorder()
    assert run_pass(rec) == 1
    assert {p for p, _ in rec.calls} == {cur.resolve()}
    assert "tick: second: config failed:" in capsys.readouterr().err


def test_no_lanes_skips_lanes_check(lines):
    _cur, second = lines
    rec = Recorder()
    assert run_pass(rec) == 0
    got = [a for p, a in rec.calls if p == second.resolve()]
    assert ("lanes", "check", "--apply") not in got
    assert len(got) == len(STEPS) - 1


def test_duplicates_collapsed(lines):
    cur, second = lines
    data = yaml.safe_load(cur.read_text())
    data["line_configs"] = {"a": str(second), "b": str(second), "self": str(cur)}
    cur.write_text(yaml.safe_dump(data))
    reset_config_cache()
    assert [ln.config_path for ln in collect_lines()] == [cur.resolve(), second.resolve()]
    rec = Recorder()
    assert run_pass(rec) == 0
    expected = _steps(False)
    assert rec.calls == [(cur.resolve(), s) for s in expected] + [
        (second.resolve(), s) for s in expected
    ]


def test_config_child_env_copies():
    src = {"A": "1"}
    out = env.config_child_env(__import__("pathlib").Path("/x/y.yaml"), src)
    assert out == {"A": "1", "ISSUESMITH_CONFIG": "/x/y.yaml"}
    assert src == {"A": "1"}


def test_tick_requires_all(lines, capsys):
    with pytest.raises(SystemExit) as info:
        main(["tick"])
    assert info.value.code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert "--all" in capsys.readouterr().err


def test_read_only_refuses(lines, monkeypatch):
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    monkeypatch.setattr(tick, "run_child", lambda *a: pytest.fail("called"))
    with pytest.raises(SystemExit) as info:
        main(["tick", "--all"])
    assert info.value.code == ERROR_EXIT["READ_ONLY"]


@pytest.mark.parametrize("code", [0, 1])
def test_main_exit_code(lines, monkeypatch, code):
    calls = []

    def fake(path, args):
        calls.append(args)
        return code if len(calls) == 2 else 0

    monkeypatch.setattr(tick, "run_child", fake)
    with pytest.raises(SystemExit) as info:
        main(["tick", "--all"])
    assert info.value.code == code
