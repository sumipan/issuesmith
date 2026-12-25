import os
import shutil
import subprocess
import sys

import pytest

from issuesmith.config import ConfigError, load_config, reset_config_cache

MODULES = (
    "issuesmith.queue_store, issuesmith.lanes, issuesmith.queue, "
    "issuesmith.engine, issuesmith.ops.dispatch, issuesmith.context_hook, "
    "issuesmith.ops.labels, issuesmith.verbs.children, issuesmith.lines.develop.split"
)


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if k != "ISSUESMITH_CONFIG"}
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config_cache()
    yield
    reset_config_cache()


def _no_phases(tmp_path):
    cfg = tmp_path / "no-phases.yaml"
    cfg.write_text("repo: owner/name\n", encoding="utf-8")
    return cfg


def test_import_without_config(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c", f"import {MODULES}"],
        cwd=tmp_path,
        env=_env(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_import_with_config_without_phases(tmp_path):
    cfg = _no_phases(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import issuesmith.ops.labels, issuesmith.verbs.children, "
            "issuesmith.lines.develop.split",
        ],
        cwd=tmp_path,
        env=_env(ISSUESMITH_CONFIG=str(cfg)),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_load_error_names_config_file(tmp_path, monkeypatch):
    cfg = _no_phases(tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert str(cfg) in exc.value.message


def test_cli_config_show_error_names_file(tmp_path):
    cfg = _no_phases(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "show"],
        cwd=tmp_path,
        env=_env(ISSUESMITH_CONFIG=str(cfg)),
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert str(cfg) in proc.stderr


def test_lazy_names_follow_config(tmp_path, monkeypatch, pytestconfig):
    import issuesmith.queue_store as queue_store

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    cfg = tmp_path / "issuesmith.yaml"
    shutil.copy(bundled, cfg)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    root = tmp_path.resolve()
    assert queue_store.REPO_ROOT.resolve() == root
    assert root in queue_store.DEFAULT_QUEUE_PATH.resolve().parents
