"""CLI errors for dispatch ``issue_number``, a missing ``run-guarded`` template and ``gh`` hints."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from issuesmith import engine, github_api
from issuesmith.cli import main as _main
from issuesmith.ops import dispatch


def main(args):
    try:
        return _main(args)
    except SystemExit as exc:
        return exc.code


@pytest.fixture
def local_forge(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))


@pytest.fixture
def no_step_code(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("step code must not run")

    monkeypatch.setattr(dispatch, "_try_python_step", boom)
    monkeypatch.setattr(dispatch, "_run_bash_step", boom)


def test_dispatch_without_issue_number(local_forge, no_step_code, capsys):
    rc = main(["dispatch", "design"])

    err = capsys.readouterr().err
    assert rc == 2
    assert "error[MISSING_ARGUMENT]: dispatch: issue_number is required" in err
    assert "hint:" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("value", ["abc", "0", "-3", "1.5"])
def test_dispatch_with_invalid_issue_number(local_forge, no_step_code, capsys, value):
    rc = main(["dispatch", "design", f"issue_number={value}"])

    err = capsys.readouterr().err
    assert rc == 2
    assert "error[INVALID_VALUE]:" in err
    assert repr(value) in err
    assert "hint:" in err
    assert "Traceback" not in err


def test_dispatch_issue_number_from_context_file_passes(
    local_forge, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "ctx.json"
    path.write_text(json.dumps({"issue_number": "7"}), encoding="utf-8")
    seen = {}

    def fake(step_id, context):
        seen.update(context)
        return 0

    monkeypatch.setattr(dispatch, "_try_python_step", fake)

    rc = main(["dispatch", "design", f"context_file={path}"])

    assert rc == 0
    assert seen["issue_number"] == "7"
    assert "issue_number" not in capsys.readouterr().err


@pytest.mark.parametrize("extra", [[], ["--requires-step", "design"]])
def test_run_guarded_missing_template(local_forge, monkeypatch, capsys, extra):
    def boom(*_a, **_k):
        raise AssertionError("must not run")

    monkeypatch.setattr(engine, "run_guarded", boom)
    monkeypatch.setattr(engine, "_evaluate_requires", boom, raising=False)

    rc = main(
        ["engine", "run-guarded", "design", "/nope.md", "--failure-status", "X", *extra]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "error[NOT_FOUND]:" in err
    assert "/nope.md" in err
    assert "hint:" in err
    assert "REJECTED" not in err


def test_gh_not_found_adds_hint(local_forge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gh", "issue", "view", "999", "--json", "body"])

    with pytest.raises(SystemExit) as exc:
        github_api.main()

    lines = capsys.readouterr().err.splitlines()
    assert exc.value.code not in (0, None)
    i = next(n for n, line in enumerate(lines) if line.startswith("error[GITHUB_API_ERROR]:"))
    assert lines[i + 1].startswith("hint:")


def test_gh_success_prints_no_extra_line(local_forge, monkeypatch, capsys):
    done = subprocess.CompletedProcess([], 0, stdout=None, stderr="")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
    monkeypatch.setattr(sys, "argv", ["gh", "issue", "list"])

    with pytest.raises(SystemExit) as exc:
        github_api.main()

    assert exc.value.code == 0
    assert capsys.readouterr().err == ""
