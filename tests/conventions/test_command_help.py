"""Every top-level command prints usage for --help / -h without side effects."""

from __future__ import annotations

import io
from pathlib import Path
import subprocess
import sys

import pytest

# Import first: modules that bind get_config at import time must not capture a patch.
import issuesmith.github_api  # noqa: F401
import issuesmith.observe.main_health  # noqa: F401
import issuesmith.ops.dispatch  # noqa: F401

import issuesmith.cli as cli
from issuesmith.config import reset_config_cache
from issuesmith.cli import _COMMAND_USAGE, _HANDLERS, main

_BUNDLED = (
    Path(__file__).resolve().parents[2]
    / "src/issuesmith/lines/develop/files/issuesmith.yaml"
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    # queue and engine load the config while building their parser, so give
    # them a valid copy of the bundled config under tmp_path.
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(_BUNDLED.read_text())
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    for var in ("ISSUESMITH_READ_ONLY", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    yield
    reset_config_cache()


def _boom(*_a, **_k):
    raise AssertionError("must not be called when printing help")


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("name", sorted(_HANDLERS))
def test_help_flag_prints_usage(name, flag, capsys):
    with pytest.raises(SystemExit) as exc:
        main([name, flag])
    assert exc.value.code == 0
    out = capsys.readouterr()
    assert out.out.strip()
    assert "error[" not in out.err


def test_command_usage_structure():
    assert set(_COMMAND_USAGE) <= set(_HANDLERS)
    for name, text in _COMMAND_USAGE.items():
        assert text.startswith(f"usage: issuesmith {name}")


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("main-health", "issuesmith.observe.main_health.check"),
        ("dispatch", "issuesmith.ops.dispatch.main"),
        ("tick", "issuesmith.ops.tick.run_pass"),
    ],
)
def test_help_has_no_side_effects(name, target, monkeypatch, capsys):
    monkeypatch.setattr("issuesmith.config.get_config", _boom)
    monkeypatch.setattr(target, _boom)
    with pytest.raises(SystemExit) as exc:
        main([name, "--help"])
    assert exc.value.code == 0
    assert f"usage: issuesmith {name}" in capsys.readouterr().out


def test_gh_help_has_no_side_effects(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr("issuesmith.config.get_config", _boom)
    with pytest.raises(SystemExit) as exc:
        main(["gh", "--help"])
    assert exc.value.code == 0
