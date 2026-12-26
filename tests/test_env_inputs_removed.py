"""Inputs taken from the environment without being asked for are gone."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import issuesmith
from issuesmith import engine
from issuesmith.config import reset_config_cache


def _write_config(path: Path, root: Path) -> None:
    data = yaml.safe_load(path.read_text())
    state = root / "state"
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(state / "q.jsonl"),
        "queue_state": str(state / "s.json"),
        "queue_lock": str(state / "q.lock"),
        "metrics": str(state / "metrics.jsonl"),
        "quota_state": str(state / "quota.json"),
        "engine_state": str(state / "engine.yaml"),
        "worktrees_dir": str(root / "worktrees"),
    }
    path.write_text(yaml.safe_dump(data))


@pytest.fixture
def cfg(tmp_path, tmp_config, monkeypatch):
    _write_config(tmp_config, tmp_path)
    monkeypatch.delenv("ISSUESMITH_TIMEOUT_SEC", raising=False)
    reset_config_cache()
    return tmp_path


def _write_state(root: Path, role: str, **extra) -> None:
    state = engine._default_state()
    state[role].update(extra)
    path = root / "state" / "engine.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(state))


def test_timeout_resolution_order_ignores_env(cfg, monkeypatch):
    role = next(iter(engine.ROLE_ENGINES))
    configured = engine._setting("DEFAULT_TIMEOUTS")[role]

    assert engine._resolve_timeout_sec(role) == configured

    monkeypatch.setenv("ISSUESMITH_TIMEOUT_SEC", "7")
    assert engine._resolve_timeout_sec(role) == configured
    monkeypatch.delenv("ISSUESMITH_TIMEOUT_SEC")

    _write_state(cfg, role, timeout_sec=3)
    assert engine._resolve_timeout_sec(role) == 3.0


def test_import_context_hook_does_not_load_dotenv(tmp_path):
    root = tmp_path / "site"
    shutil.copytree(
        Path(issuesmith.__file__).parent,
        root / "lib" / "pkg" / "issuesmith",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (root / ".env").write_text("ISSUESMITH_TEST_DOTENV_MARKER=loaded\n")
    code = (
        "import json, os\n"
        "before = dict(os.environ)\n"
        "import issuesmith.context_hook as m\n"
        "assert m.__file__.startswith(%r), m.__file__\n"
        "print(json.dumps({'same': before == dict(os.environ),"
        " 'marker': os.environ.get('ISSUESMITH_TEST_DOTENV_MARKER')}))\n"
    ) % str(root)
    env = {
        k: v
        for k, v in __import__("os").environ.items()
        if k != "PYTHONPATH" and not k.startswith("ISSUESMITH_")
    }
    env["PYTHONPATH"] = str(root / "lib" / "pkg")
    script = tmp_path / "probe.py"
    script.write_text(code)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result == {"same": True, "marker": None}
