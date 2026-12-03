"""Reference develop line acceptance tests."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.io import done as ghdag_done
from ghdag.metrics import FailureClass

from issuesmith.andon import list_open
from issuesmith.bump_commits import BUMP_SUBJECT_PREFIX
from issuesmith.config import RepairConfig, ReviewConfig, StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.language import EN
from issuesmith.lines import LINES, extract_line
from issuesmith.lines.develop import prepare as develop_prepare
from issuesmith.lines.develop.hooks import (
    COMMENT_MARKER,
    DevelopLineHooks,
    _stderr_tail,
    format_failure_comment,
    parse_line_key,
)
from issuesmith.task_failure import parse_records

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE_FILES = _REPO_ROOT / "src" / "issuesmith" / "lines" / "develop" / "files"
_LINE_DEV_DIR = _REPO_ROOT / "src" / "issuesmith" / "lines" / "develop"

_ALLOWED_ISSMITH_IMPORTS = frozenset(
    {
        "issuesmith.cli_errors",
        "issuesmith.contract",
        "issuesmith.verbs",
        "issuesmith.gates",
        "issuesmith.config",
        "issuesmith.andon",
        "issuesmith.forge",
        "issuesmith.bump_commits",
        "issuesmith.version_policy",
        "issuesmith.merge",
        "issuesmith.diagnose",
        "issuesmith.engine",
    }
)

_FAKE_AGENT = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    PROMPT=""
    if [[ ! -t 0 ]]; then
      PROMPT="$(cat)"
    fi
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -p|--print|--prompt)
          if [[ $# -ge 2 && "$2" != -* ]]; then
            PROMPT="$2"
            shift 2
          else
            shift
          fi
          ;;
        --model|--output-format|--sandbox)
          shift 2
          ;;
        --stream-partial-output|--force)
          shift
          ;;
        --resume)
          shift 2
          ;;
        *)
          shift
          ;;
      esac
    done
    MODE_FILE="$(dirname "$0")/fake-engine-mode"
    MODE="good"
    if [[ -f "$MODE_FILE" ]]; then
      MODE="$(cat "$MODE_FILE")"
    fi
    STATE_FILE="$(dirname "$0")/fake-engine-state"
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      git config user.email "t@example.com" 2>/dev/null || true
      git config user.name "T" 2>/dev/null || true
    fi
    if [[ "$PROMPT" == *"Review order"* ]] || [[ "$PROMPT" == *"REVIEW_PASS"* ]]; then
      case "$MODE" in
        review_repair_breaks_tests)
          REVIEW_ROUND=0
          if [[ -f "$STATE_FILE" ]]; then
            REVIEW_ROUND="$(cat "$STATE_FILE")"
          fi
          if [[ "$REVIEW_ROUND" == "0" ]]; then
            echo 1 >"$STATE_FILE"
            printf '%s\\n' 'PIPELINE_STATUS: REVIEW_FAILED'
            exit 1
          fi
          ;;
        review_advance_clean)
          ORIGIN="$(git remote get-url origin)"
          PUSH_DIR="$(mktemp -d)"
          if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
            git -C "$PUSH_DIR" config user.email "t@example.com"
            git -C "$PUSH_DIR" config user.name "T"
            mkdir -p "$PUSH_DIR/src"
            printf 'OTHER = 1\\n' >"$PUSH_DIR/src/other.py"
            git -C "$PUSH_DIR" add src/other.py
            git -C "$PUSH_DIR" commit -m "advance main cleanly" || true
            git -C "$PUSH_DIR" push origin main || true
            rm -rf "$PUSH_DIR"
          fi
          ;;
        review_advance_conflict)
          ORIGIN="$(git remote get-url origin)"
          PUSH_DIR="$(mktemp -d)"
          if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
            git -C "$PUSH_DIR" config user.email "t@example.com"
            git -C "$PUSH_DIR" config user.name "T"
            printf 'VALUE = 3\\n' >"$PUSH_DIR/src/feature.py"
            git -C "$PUSH_DIR" add src/feature.py
            git -C "$PUSH_DIR" commit -m "advance main with conflict" || true
            git -C "$PUSH_DIR" push origin main || true
            rm -rf "$PUSH_DIR"
          fi
          ;;
      esac
      printf '%s\\n' 'PIPELINE_STATUS: REVIEW_PASS'
      exit 0
    fi
    TARGET="src/feature.py"
    case "$MODE" in
      bad_lint)
        printf 'import os\\n\\nVALUE = 2\\n' >>"$TARGET"
        git add src/feature.py
        git commit -m "fake engine change" || true
        ;;
      review_repair_breaks_tests)
        REPAIR_ROUND=0
        if [[ -f "$STATE_FILE" ]]; then
          REPAIR_ROUND="$(cat "$STATE_FILE")"
        fi
        if [[ "$REPAIR_ROUND" -ge 1 ]]; then
          printf 'VALUE = 99\\n' >"$TARGET"
          printf '%s\\n' \
            'from src import feature' \
            '' \
            'def test_value() -> None:' \
            '    assert feature.VALUE == 2' \
            >tests/test_feature.py
          git add src/feature.py tests/test_feature.py
          git commit -m "review repair breaks tests" || true
        else
          printf 'VALUE = 2\\n' >"$TARGET"
          printf '%s\\n' \
            'from src import feature' \
            '' \
            'def test_value() -> None:' \
            '    assert feature.VALUE == 2' \
            >tests/test_feature.py
          git add src/feature.py tests/test_feature.py
          git commit -m "fake engine change" || true
        fi
        ;;
      command_gate_good)
        printf '2\\n' >src/value.txt
        git add src/value.txt
        git commit -m "fake engine change" || true
        ;;
      good|review_advance_clean|review_advance_conflict)
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      autofix_lint)
        printf 'VALUE = 2   \\n' >"$TARGET"
        printf '%s\\n' \\
          'from src import feature' \\
          '' \\
          'def test_value() -> None:' \\
          '    assert feature.VALUE == 2' \\
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      autofix_tracked)
        printf 'VALUE = 2   \\n' >"$TARGET"
        printf '%s\\n' \\
          'from src import feature' \\
          '' \\
          'def test_value() -> None:' \\
          '    assert feature.VALUE == 2' \\
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        printf 'VALUE = 2\\n' >"$TARGET"
        ;;
      out_of_scope)
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        mkdir -p docs
        printf 'note\\n' >docs/note.md
        git add src/feature.py tests/test_feature.py docs/note.md
        git commit -m "fake engine change" || true
        ;;
      base_conflict)
        git rebase --abort 2>/dev/null || true
        git merge --abort 2>/dev/null || true
        ORIGIN="$(git remote get-url origin)"
        PUSH_DIR="$(mktemp -d)"
        if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
          git -C "$PUSH_DIR" config user.email "t@example.com"
          git -C "$PUSH_DIR" config user.name "T"
          printf 'VALUE = 3\\n' >"$PUSH_DIR/src/feature.py"
          git -C "$PUSH_DIR" add src/feature.py
          git -C "$PUSH_DIR" commit -m "advance main" || true
          git -C "$PUSH_DIR" push origin main || true
          rm -rf "$PUSH_DIR"
        fi
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      *)
        echo "unknown mode: $MODE" >&2
        exit 1
        ;;
    esac
    exit 0
    """
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _make_host_repo(tmp_path: Path, slug: str) -> Path:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    host = tmp_path / "host"
    subprocess.run(
        ["git", "init", "-b", "main", str(seed)],
        capture_output=True,
        check=True,
    )
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "src").mkdir()
    (seed / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (seed / "tests").mkdir()
    (seed / "tests" / "test_feature.py").write_text(
        "from src import feature\n\n\ndef test_value():\n    assert feature.VALUE == 1\n",
        encoding="utf-8",
    )
    (seed / "pyproject.toml").write_text(
        '[project]\nname = "ref-host"\nversion = "0.0.0"\n\n'
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n\n"
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nextend-select = ["W291"]\n',
        encoding="utf-8",
    )
    (seed / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    checks_dir = seed / ".issuesmith"
    checks_dir.mkdir()
    (checks_dir / "checks.yaml").write_text(
        yaml.safe_dump(
            {
                "lint": {
                    "command": ["ruff", "check", "src", "tests"],
                    "fix_command": ["ruff", "check", "--fix", "src", "tests"],
                },
                "test": {
                    "command": [sys.executable, "-m", "pytest", "-q", "tests"],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (seed / "jobs").mkdir()
    (seed / "logs").mkdir()
    extract_line("develop", seed)
    cfg_path = seed / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["repo"] = slug
    data["supported_repos"] = [slug]
    for role in ("implementation", "review"):
        eng = data.get("engines", {}).get(role)
        if isinstance(eng, dict):
            eng.pop("allowed", None)
            eng["heavy"] = [["cursor", "auto"]]
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "clone", str(origin), str(host)],
        capture_output=True,
        check=True,
    )
    _git(host, "config", "user.email", "t@example.com")
    _git(host, "config", "user.name", "T")
    (host / "bin").mkdir()
    fake_cli = host / "bin" / "cursor-agent"
    fake_cli.write_text(_FAKE_AGENT, encoding="utf-8")
    fake_cli.chmod(0o755)
    (host / "jobs").mkdir(exist_ok=True)
    (host / "logs").mkdir(exist_ok=True)
    (host / ".pipeline-state").mkdir(exist_ok=True)
    return host


def _make_command_gate_host(tmp_path: Path, slug: str) -> Path:
    """Reference host without Python sources; lint/tests use shell commands (#7788)."""
    seed = tmp_path / "seed_cmd"
    origin = tmp_path / "origin.git"
    host = tmp_path / "host_cmd"
    subprocess.run(
        ["git", "init", "-b", "main", str(seed)],
        capture_output=True,
        check=True,
    )
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "src").mkdir()
    (seed / "src" / "value.txt").write_text("1\n", encoding="utf-8")
    tools = seed / "tools"
    tools.mkdir()
    for name in ("lint.sh", "test.sh"):
        script = tools / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    (seed / "jobs").mkdir()
    (seed / "logs").mkdir()
    extract_line("develop", seed)
    cfg_path = seed / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["repo"] = slug
    data["supported_repos"] = [slug]
    checks_dir = seed / ".issuesmith"
    checks_dir.mkdir(exist_ok=True)
    (checks_dir / "checks.yaml").write_text(
        yaml.safe_dump(
            {
                "lint": {"command": ["./tools/lint.sh"]},
                "test": {"command": ["./tools/test.sh"]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    for role in ("implementation", "review"):
        eng = data.get("engines", {}).get(role)
        if isinstance(eng, dict):
            eng.pop("allowed", None)
            eng["heavy"] = [["cursor", "auto"]]
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "clone", str(origin), str(host)],
        capture_output=True,
        check=True,
    )
    _git(host, "config", "user.email", "t@example.com")
    _git(host, "config", "user.name", "T")
    (host / "bin").mkdir()
    fake_cli = host / "bin" / "cursor-agent"
    fake_cli.write_text(_FAKE_AGENT, encoding="utf-8")
    fake_cli.chmod(0o755)
    (host / "jobs").mkdir(exist_ok=True)
    (host / "logs").mkdir(exist_ok=True)
    (host / ".pipeline-state").mkdir(exist_ok=True)
    return host


def _init_feature_seed(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_feature.py").write_text(
        "from src import feature\n\n\ndef test_value():\n    assert feature.VALUE == 1\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "ref-host"\nversion = "0.0.0"\n\n'
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n\n"
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nextend-select = ["W291"]\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo / "jobs").mkdir()
    (repo / "logs").mkdir()


def _make_target_forge_root(tmp_path: Path) -> tuple[Path, Path]:
    """Target checkout at forge_root plus a bare origin for clone/push."""
    seed = tmp_path / "target_seed"
    origin = tmp_path / "target.git"
    forge_root = tmp_path / "target_forge"
    _init_feature_seed(seed)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "clone", str(origin), str(forge_root)],
        capture_output=True,
        check=True,
    )
    _git(forge_root, "config", "user.email", "t@example.com")
    _git(forge_root, "config", "user.name", "T")
    return forge_root, origin


def _make_detached_develop_host(
    tmp_path: Path,
    *,
    host_slug: str,
    supported_repos: list[str],
) -> Path:
    host = tmp_path / "host_detached"
    subprocess.run(
        ["git", "init", "-b", "main", str(host)],
        capture_output=True,
        check=True,
    )
    _git(host, "config", "user.email", "t@example.com")
    _git(host, "config", "user.name", "T")
    (host / "host-readme.md").write_text("detached host\n", encoding="utf-8")
    _git(host, "add", "host-readme.md")
    _git(host, "commit", "-m", "host init")
    extract_line("develop", host)
    cfg_path = host / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["repo"] = host_slug
    data["supported_repos"] = list(supported_repos)
    data["host_is_repo_checkout"] = False
    for role in ("implementation", "review"):
        eng = data.get("engines", {}).get(role)
        if isinstance(eng, dict):
            eng.pop("allowed", None)
            eng["heavy"] = [["cursor", "auto"]]
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    _git(host, "add", "issuesmith.yaml")
    _git(host, "commit", "-m", "wiring")
    (host / "bin").mkdir(exist_ok=True)
    fake_cli = host / "bin" / "cursor-agent"
    fake_cli.write_text(_FAKE_AGENT, encoding="utf-8")
    fake_cli.chmod(0o755)
    (host / "jobs").mkdir(exist_ok=True)
    (host / "logs").mkdir(exist_ok=True)
    (host / ".pipeline-state").mkdir(exist_ok=True)
    return host


def _clone_target(external_dir: Path, target_slug: str, origin: Path) -> Path:
    repo_name = target_slug.split("/")[-1]
    clone_dir = external_dir / repo_name
    external_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", str(origin), str(clone_dir)],
        capture_output=True,
        check=True,
    )
    _git(clone_dir, "config", "user.email", "t@example.com")
    _git(clone_dir, "config", "user.name", "T")
    return clone_dir


def _cross_repo_issue_body(target_slug: str) -> str:
    return textwrap.dedent(
        f"""\
        ```yaml
        target_repo: {target_slug}
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Task
        Bump VALUE in src/feature.py.
        """
    )


def _issue_body(*, acceptance_yaml: str | None = None) -> str:
    base = textwrap.dedent(
        """\
        ```yaml
        target_repo: example/reference-host
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Task
        Bump VALUE in src/feature.py.
        """
    )
    if acceptance_yaml is None:
        return base
    ac = (
        "## Acceptance Criteria\n\n"
        "```yaml\n"
        f"{acceptance_yaml.strip()}\n"
        "```\n"
    )
    return base + "\n" + ac


def _broken_acceptance_issue_body() -> str:
    return textwrap.dedent(
        """\
        ```yaml
        target_repo: example/reference-host
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Acceptance Criteria

        ```yaml
        paths_must_exist: [
        ```
        """
    )


_RUNNER_TIMEOUT_SEC = 60.0
_RUNNER_STOP_GRACE_SEC = 10.0


@pytest.fixture
def runner_procs(monkeypatch: pytest.MonkeyPatch):
    """Record ghdag runners and assert they exit after each test (refs #7257)."""
    recorded: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        argv = list(args[0]) if args else list(kwargs.get("args") or [])
        if "ghdag" in argv and "run" in argv:
            recorded.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    yield recorded
    for proc in recorded:
        assert proc.poll() is not None, "ghdag run process still running after test"


@pytest.fixture
def host_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_procs):
    slug = "example/reference-host"
    host = _make_host_repo(tmp_path, slug)
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    (tmp_path / "queue").mkdir()
    bin_dir = host / "bin"
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(host / "issuesmith.yaml"),
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(forge_root),
        "ISSUESMITH_QUEUE_DIR": str(tmp_path / "queue"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GHDAG_TASK_ENV_ALLOW": "*",
    }
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        env.pop(key, None)
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(host)
    reset_config_cache()
    client = get_forge()
    yield host, client, env, slug
    reset_config_cache()


@pytest.fixture
def command_gate_host_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_procs):
    slug = "example/reference-host"
    host = _make_command_gate_host(tmp_path, slug)
    forge_root = tmp_path / "forge_cmd"
    forge_root.mkdir()
    (tmp_path / "queue_cmd").mkdir()
    bin_dir = host / "bin"
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(host / "issuesmith.yaml"),
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(forge_root),
        "ISSUESMITH_QUEUE_DIR": str(tmp_path / "queue_cmd"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GHDAG_TASK_ENV_ALLOW": "*",
    }
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        env.pop(key, None)
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(host)
    reset_config_cache()
    client = get_forge()
    yield host, client, env, slug
    reset_config_cache()


def _cross_repo_env(
    tmp_path: Path,
    *,
    host_slug: str,
    supported_repos: list[str],
    clone_slugs: list[str],
    origin: Path,
    forge_root: Path,
) -> tuple[Path, Path, dict[str, str], str]:
    external_dir = (tmp_path / "external").resolve()
    host = _make_detached_develop_host(
        tmp_path,
        host_slug=host_slug,
        supported_repos=supported_repos,
    )
    cfg_path = host / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data.setdefault("paths", {})["external_dir"] = str(external_dir)
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    for slug in clone_slugs:
        _clone_target(external_dir, slug, origin)
    (tmp_path / "queue").mkdir()
    bin_dir = host / "bin"
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(host / "issuesmith.yaml"),
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(forge_root),
        "ISSUESMITH_QUEUE_DIR": str(tmp_path / "queue"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GHDAG_TASK_ENV_ALLOW": "*",
    }
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        env.pop(key, None)
    return host, external_dir, env, host_slug


@pytest.fixture
def cross_repo_same_target_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_procs):
    """Host is detached; Issues and target work share one supported repo slug."""
    target_slug = "example/reference-host"
    forge_root, origin = _make_target_forge_root(tmp_path)
    host, external_dir, env, host_slug = _cross_repo_env(
        tmp_path,
        host_slug=target_slug,
        supported_repos=[target_slug],
        clone_slugs=[target_slug],
        origin=origin,
        forge_root=forge_root,
    )
    clone_dir = external_dir / target_slug.split("/")[-1]
    env["GHDAG_FORGE_ROOT"] = str(clone_dir)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(host)
    reset_config_cache()
    client = get_forge()
    yield host, client, env, host_slug, target_slug, clone_dir, external_dir
    reset_config_cache()


@pytest.fixture
def cross_repo_other_target_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_procs):
    """Issues on one slug; implementation targets another supported repo."""
    host_slug = "example/host-a"
    target_slug = "example/reference-host"
    forge_root, origin = _make_target_forge_root(tmp_path)
    host, external_dir, env, _ = _cross_repo_env(
        tmp_path,
        host_slug=host_slug,
        supported_repos=[host_slug, target_slug],
        clone_slugs=[target_slug],
        origin=origin,
        forge_root=forge_root,
    )
    clone_dir = external_dir / target_slug.split("/")[-1]
    env["GHDAG_FORGE_ROOT"] = str(clone_dir)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(host)
    reset_config_cache()
    client = get_forge()
    yield host, client, env, host_slug, target_slug, clone_dir, external_dir
    reset_config_cache()


@pytest.fixture
def no_pr_target_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_procs):
    """Detached host with target_remotes pointing at a bare repo (no pre-clone)."""
    target_slug = "example/reference-host"
    _forge_root, origin = _make_target_forge_root(tmp_path)
    bare_path = str(origin.resolve())
    external_dir = (tmp_path / "external").resolve()
    host = _make_detached_develop_host(
        tmp_path,
        host_slug=target_slug,
        supported_repos=[target_slug],
    )
    cfg_path = host / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data.setdefault("paths", {})["external_dir"] = str(external_dir)
    data["target_remotes"] = {target_slug: bare_path}
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    (tmp_path / "queue").mkdir()
    bin_dir = host / "bin"
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(host / "issuesmith.yaml"),
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(origin),
        "ISSUESMITH_QUEUE_DIR": str(tmp_path / "queue"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GHDAG_TASK_ENV_ALLOW": "*",
    }
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        env.pop(key, None)
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    from issuesmith import worktree as worktree_mod
    from issuesmith.verbs import worktree as verbs_worktree_mod

    _orig_clone_if_missing = worktree_mod.clone_if_missing

    def _clone_if_missing_with_identity(
        clone_path: Path, target_repo: str, base_branch: str
    ) -> None:
        _orig_clone_if_missing(clone_path, target_repo, base_branch)
        if clone_path.is_dir():
            _git(clone_path, "config", "user.email", "t@example.com")
            _git(clone_path, "config", "user.name", "T")

    monkeypatch.setattr(worktree_mod, "clone_if_missing", _clone_if_missing_with_identity)
    monkeypatch.setattr(verbs_worktree_mod, "clone_if_missing", _clone_if_missing_with_identity)
    monkeypatch.chdir(host)
    reset_config_cache()
    client = get_forge()
    yield host, client, env, target_slug, origin, external_dir, bare_path
    reset_config_cache()


def _issue_comments(client, number: int) -> list[str]:
    comments = client.get_issue_comments(number)
    return [str(c.get("body") or "") for c in comments if isinstance(c, dict)]


def _set_fake_engine_mode(host: Path, mode: str) -> None:
    (host / "bin" / "fake-engine-mode").write_text(mode, encoding="utf-8")
    state = host / "bin" / "fake-engine-state"
    if state.is_file():
        state.unlink()


def _labels(client, number: int) -> set[str]:
    raw = client.issue_get(number, fields=["labels", "state"])["labels"]
    return {lb["name"] for lb in raw if isinstance(lb, dict)}


def _watch_once(env: dict[str, str], host: Path) -> int:
    proc = subprocess.run(
        [
            "python3",
            "-m",
            "ghdag",
            "watch",
            "workflows",
            "--once",
            "--exec-jsonl",
            str(host / "jobs" / "exec.jsonl"),
        ],
        cwd=host,
        env=env,
        capture_output=True,
        text=True,
    )
    return proc.returncode


_STOP_HOOKS = textwrap.dedent(
    """\
    import os
    import signal
    from pathlib import Path

    from ghdag.dag.hooks import DefaultHooks

    _UUIDS = set(os.environ["DEVELOP_LINE_TEST_UUIDS"].split(","))
    _DONE_DIR = Path(os.environ["DEVELOP_LINE_TEST_DONE_DIR"])


    class StopWhenDoneHooks(DefaultHooks):
        def __init__(self):
            self._terminal = set()

        def _mark(self, uuid):
            self._terminal.add(uuid)
            if all(u in self._terminal or (_DONE_DIR / u).exists() for u in _UUIDS):
                os.kill(os.getpid(), signal.SIGINT)

        def on_task_success(self, uuid, task, metrics):
            self._mark(uuid)

        def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
            self._mark(uuid)

        def on_task_rejected(self, uuid, task, retry_depth, is_final, metrics):
            if is_final:
                self._mark(uuid)

        def on_task_dep_failed(self, uuid, task, failed_dep):
            self._mark(uuid)

        def on_task_empty_result(self, uuid, task, stderr_text, metrics):
            self._mark(uuid)

        def on_task_cancelled(self, uuid, task):
            self._mark(uuid)


    HOOKS_CLASS = StopWhenDoneHooks
    """
)


def _stop_runner(proc: subprocess.Popen[bytes]) -> None:
    """Stop a ghdag runner started by this module; no-op if it already exited.

    SIGTERM lets the runner terminate its task process groups before exiting;
    SIGKILL is the fallback after _RUNNER_STOP_GRACE_SEC.
    """
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=_RUNNER_STOP_GRACE_SEC)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _run_dag_once(
    env: dict[str, str],
    host: Path,
    *,
    timeout_sec: float = _RUNNER_TIMEOUT_SEC,
    hook_modules: list[str] | None = None,
) -> None:
    """Run ``ghdag run`` until every queued task is terminal.

    Fails the test (pytest.fail) if the runner is still running after
    timeout_sec; the runner is stopped on every exit path.
    """
    exec_path = host / "jobs" / "exec.jsonl"
    if not exec_path.exists():
        return
    uuids: list[str] = []
    for line in exec_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        uuids.append(json.loads(line)["uuid"])
    done_dir = host / "jobs" / "done"
    if all((done_dir / uuid).exists() for uuid in uuids):
        return
    hooks_dir = host / "bin" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "develop_line_stop_hooks.py").write_text(_STOP_HOOKS, encoding="utf-8")
    run_env = {
        **env,
        "PYTHONPATH": f"{hooks_dir}{os.pathsep}{env.get('PYTHONPATH', '')}",
        "DEVELOP_LINE_TEST_UUIDS": ",".join(uuids),
        "DEVELOP_LINE_TEST_DONE_DIR": str(done_dir),
    }
    modules = hook_modules or ["develop_line_stop_hooks"]
    cmd = [
        "python3",
        "-m",
        "ghdag",
        "run",
        str(exec_path),
        "--interval-sec",
        "0.2",
    ]
    for module in modules:
        cmd.extend(["--hooks", module])
    proc = subprocess.Popen(
        cmd,
        cwd=host,
        env=run_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            unfinished = [u for u in uuids if not (done_dir / u).exists()]
            _stop_runner(proc)
            pytest.fail(
                f"ghdag run on {exec_path} did not finish within {timeout_sec}s; unfinished tasks: {unfinished!r}"
            )
    finally:
        _stop_runner(proc)


def _open_andons_diagnostic(client) -> str:
    """Format open Andons for pytest failures (refs #8596)."""
    open_andons = list_open(client)
    if not open_andons:
        return "open andons: (none)"
    lines: list[str] = []
    for andon in open_andons:
        lines.append(
            "kind="
            f"{andon.kind!r} rule_id={andon.rule_id!r} summary={andon.summary!r} "
            f"evidence={andon.evidence!r}"
        )
    return "open andons:\n" + "\n".join(lines)


def _assert_outcome_done(client, outcome: str) -> None:
    assert outcome == "done", f"expected done, got {outcome!r}\n{_open_andons_diagnostic(client)}"


def _run_until(
    client,
    number: int,
    env: dict[str, str],
    host: Path,
    *,
    expect_done: bool = True,
    max_rounds: int = 40,
) -> str:
    for _ in range(max_rounds):
        labels = _labels(client, number)
        state = client.issue_get(number, fields=["state"])["state"]
        if "issuesmith:develop-done" in labels:
            return "done"
        if list_open(client):
            return "andon"
        if any(lb.endswith(":andon-decision") or lb == "issuesmith:andon-decision" for lb in labels):
            return "andon"
        if expect_done and state == "CLOSED" and "issuesmith:develop-done" in labels:
            return "done"
        _watch_once(env, host)
        _run_dag_once(env, host)
    return "timeout"


def test_run_until_reports_unexpected_andon(monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #8596 — unexpected Andon diagnostics include kind, rule_id, summary, evidence."""
    from issuesmith.andon import Andon

    sample = Andon(
        id="issuesmith:1:merge:0",
        kind="broken",
        issue=1,
        step="merge",
        summary="merge: could not commit gate auto-fixes",
        evidence="Author identity unknown",
        rule_id="merge.gate_autofix",
    )
    monkeypatch.setattr(sys.modules[__name__], "list_open", lambda _client: [sample])
    with pytest.raises(AssertionError) as exc_info:
        _assert_outcome_done(MagicMock(), "andon")
    message = str(exc_info.value)
    assert sample.kind in message
    assert sample.rule_id in message
    assert sample.summary in message
    assert sample.evidence in message


def test_run_dag_once_stops_runner_that_never_finishes(tmp_path: Path, runner_procs) -> None:
    """refs #7257 AC1: timeout stops runner and task when the queue never finishes."""
    host = tmp_path
    jobs = host / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    pid_file = jobs / "never-ends.pid"
    task_script = jobs / "never_ends_sleep.py"
    task_script.write_text(
        textwrap.dedent(
            f"""\
            import os
            import signal
            from pathlib import Path

            Path({str(pid_file)!r}).write_text(str(os.getpid()))
            signal.pause()
            """
        ),
        encoding="utf-8",
    )
    order = jobs / "20261118120000-shell-order-never-ends.md"
    order.write_text(f"exec python3 {task_script}\n", encoding="utf-8")
    exec_path = jobs / "exec.jsonl"
    exec_path.write_text(
        json.dumps(
            {
                "uuid": "never-ends",
                "command": f"bash -o pipefail {order}",
                "idempotency_key": "develop-line-test:never-ends",
                "result_path": "jobs/never-ends-result.md",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
    }
    with pytest.raises(pytest.fail.Exception) as excinfo:
        _run_dag_once(env, host, timeout_sec=2.0)
    msg = str(excinfo.value)
    assert str(exec_path) in msg
    assert "never-ends" in msg
    assert runner_procs
    for proc in runner_procs:
        assert proc.poll() is not None
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_issue_flows_when_host_is_not_target_checkout(cross_repo_same_target_env) -> None:
    host, client, env, host_slug, target_slug, target_checkout, external_dir = (
        cross_repo_same_target_env
    )
    number = client.issue_create(
        "cross same target",
        _cross_repo_issue_body(host_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    show = _git(target_checkout, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    host_wt = _git(host, "worktree", "list", "--porcelain")
    assert host_wt.returncode == 0, host_wt.stderr
    host_wt_paths = [
        line[9:] for line in host_wt.stdout.splitlines() if line.startswith("worktree ")
    ]
    assert len(host_wt_paths) == 1
    assert host_wt_paths[0] == str(host.resolve())
    host_branches = _git(host, "branch", "--list", "feat/*")
    assert not host_branches.stdout.strip()
    clone_dir = external_dir / target_slug.split("/")[-1]
    clone_wt = _git(clone_dir, "worktree", "list")
    assert f"issue-{number}-" not in clone_wt.stdout
    clone_branches = _git(clone_dir, "branch", "--list", f"feat/issue-{number}-*")
    assert not clone_branches.stdout.strip()


def test_issue_flows_to_other_target_repo_when_host_is_not_target_checkout(
    cross_repo_other_target_env,
) -> None:
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    number = client.issue_create(
        "cross other target",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    show = _git(target_checkout, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    pulls = client.pr_list(state="all", repo=target_slug)
    head_prefix = f"feat/issue-{number}-"
    merged = [
        p
        for p in pulls
        if str(p.get("headRefName") or "").startswith(head_prefix)
        and str(p.get("state") or "").upper() == "CLOSED"
    ]
    assert merged, f"expected merged PR on {target_slug}, got {pulls!r}"
    pr = client.pr_get(int(merged[0]["number"]), repo=target_slug)
    body = str(pr.get("body") or "")
    assert f"Refs {host_slug}#{number}" in body
    assert "Closes " not in body
    reason = client.issue_get(number, fields=["state_reason"])["state_reason"]
    assert reason == "completed"


def test_issue_flows_from_ready_to_done_on_local_forge(host_env) -> None:
    host, client, env, _slug = host_env
    number = client.issue_create("develop line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    forge_used = Path(getattr(client, "_root", env["GHDAG_FORGE_ROOT"]))
    pulls = client.pr_list(state="all")
    issue_ref = re.compile(rf"(?<!\d)#{number}(?!\d)")
    pr_candidates = [
        p
        for p in pulls
        if issue_ref.search(str(p.get("title") or ""))
        and str(p.get("headRefName") or "").startswith(f"feat/issue-{number}-")
    ]
    assert pr_candidates, f"expected PR for issue #{number}, got {pulls!r}"
    pr = pr_candidates[0]
    pr_num = int(pr["number"])
    head = str(pr.get("headRefName") or "")
    assert head.startswith(f"feat/issue-{number}-"), head
    assert str(pr.get("state") or "").upper() == "CLOSED", pr
    pull_path = forge_used / ".forge" / "pulls" / f"{pr_num}.json"
    assert pull_path.is_file(), f"missing local-forge pull record: {pull_path}"
    pull = json.loads(pull_path.read_text(encoding="utf-8"))
    assert pull.get("merged") is True, pull


def test_review_repair_breaking_tests_blocks_merge(host_env) -> None:
    """Refs sumipan/issuesmith#7676 AC7 — review repair is lint/tests re-checked."""
    host, client, env, _slug = host_env
    main_feature = _git(host, "show", "main:src/feature.py")
    assert main_feature.returncode == 0
    assert "VALUE = 1" in main_feature.stdout
    _set_fake_engine_mode(host, "review_repair_breaks_tests")
    number = client.issue_create("review recheck", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels
    after = _git(host, "show", "main:src/feature.py")
    assert after.returncode == 0
    assert after.stdout == main_feature.stdout


def test_failing_verify_raises_andon_and_resume_continues_from_verify(
    host_env,
) -> None:
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "bad_lint")
    number = client.issue_create("repair line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=60)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    assert open_andons[0].kind == "decision"
    andon_id = open_andons[0].id
    _set_fake_engine_mode(host, "good")
    proc = subprocess.run(
        ["python3", "-m", "issuesmith", "andon", "answer", andon_id, "resume"],
        cwd=host,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"


def test_no_pr_target_clones_from_configured_remote(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC1 — prepare clones from target_remotes bare path."""
    host, client, env, target_slug, origin, external_dir, bare_path = no_pr_target_env
    clone_dir = external_dir / target_slug.split("/")[-1]
    assert not clone_dir.exists()
    number = client.issue_create("no pr clone", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    for _ in range(40):
        if clone_dir.is_dir():
            break
        _watch_once(env, host)
        _run_dag_once(env, host)
    assert clone_dir.is_dir(), "prepare did not create external clone"
    remote = _git(clone_dir, "remote", "get-url", "origin")
    assert remote.returncode == 0, remote.stderr
    assert Path(remote.stdout.strip()).resolve() == Path(bare_path).resolve()


def test_no_pr_target_merges_by_fast_forward(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC2 — merge fast-forwards base without opening a PR."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    main_before = _git(origin, "rev-parse", "main").stdout.strip()
    number = client.issue_create("no pr merge", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    main_after = _git(origin, "rev-parse", "main").stdout.strip()
    assert _git(
        origin, "merge-base", "--is-ancestor", main_before, main_after
    ).returncode == 0
    show = _git(origin, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    comments = _issue_comments(client, number)
    assert any("without a pull request" in body for body in comments)
    assert any(main_after in body for body in comments)
    pulls = client.pr_list(state="all", repo=target_slug)
    assert not pulls


def test_no_pr_target_rebases_when_base_advanced(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC3 — merge rebases cleanly when base moves during review."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    _set_fake_engine_mode(host, "review_advance_clean")
    main_before = _git(origin, "rev-parse", "main").stdout.strip()
    number = client.issue_create("no pr rebase", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    merges = _git(origin, "rev-list", "--merges", f"{main_before}..main")
    assert merges.returncode == 0, merges.stderr
    assert not merges.stdout.strip()
    feature = _git(origin, "show", "main:src/feature.py")
    assert "VALUE = 2" in feature.stdout
    other = _git(origin, "show", "main:src/other.py")
    assert other.returncode == 0, other.stderr
    assert "OTHER = 1" in other.stdout


def test_no_pr_target_rebase_conflict_stops_with_andon(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC4 — rebase conflict on merge opens blocked andon."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    _set_fake_engine_mode(host, "review_advance_conflict")
    number = client.issue_create("no pr conflict", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=60)
    assert outcome == "andon"
    open_andons = list_open(client)
    diag = _open_andons_diagnostic(client)
    assert open_andons, diag
    andon = next((a for a in open_andons if a.rule_id == "merge.rebase_conflict"), None)
    assert andon is not None, diag
    assert andon.kind == "blocked"
    show = _git(origin, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 3" in show.stdout
    state = client.issue_get(number, fields=["state"])["state"]
    assert state != "CLOSED"


def test_no_pr_merge_commits_gate_autofix_on_bare_main(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 — merge commits verify lint autofixes before no-PR push."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    # Leaves a tracked, uncommitted fix in the worktree whether or not ruff
    # is on PATH, so the result does not depend on the lint gate's autofix.
    _set_fake_engine_mode(host, "autofix_tracked")
    number = client.issue_create("no pr autofix", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    _assert_outcome_done(client, outcome)
    feature = _git(origin, "show", "main:src/feature.py")
    assert feature.returncode == 0, feature.stderr
    assert feature.stdout == "VALUE = 2\n"
    subjects = _git(origin, "log", "--format=%s", "main").stdout.splitlines()
    assert "Apply gate auto-fixes" in subjects


def test_milestone_parent_stops_at_prepare(host_env) -> None:
    """refs #7357: scope:milestone parents stop at prepare before a worktree exists."""
    host, client, env, _slug = host_env
    number = client.issue_create("milestone parent", _issue_body())
    client.issue_update(
        number,
        labels_add=["issuesmith:develop-ready", "scope:milestone"],
    )
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "prepare"
    assert andon.rule_id == "prepare.milestone_parent"
    assert andon.summary == EN.messages["prepare.milestone_parent"]
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels
    host_wt = _git(host, "worktree", "list", "--porcelain")
    assert host_wt.returncode == 0, host_wt.stderr
    host_wt_paths = [
        line[9:] for line in host_wt.stdout.splitlines() if line.startswith("worktree ")
    ]
    assert len(host_wt_paths) == 1
    assert not _git(host, "branch", "--list", f"feat/issue-{number}-*").stdout.strip()


def test_milestone_parent_stops_at_prepare_when_host_is_detached(
    cross_repo_same_target_env,
) -> None:
    """refs #7357: milestone blocking uses Issue labels only on a detached host."""
    host, client, env, host_slug, target_slug, target_checkout, external_dir = (
        cross_repo_same_target_env
    )
    number = client.issue_create(
        "milestone parent detached",
        _cross_repo_issue_body(host_slug),
    )
    client.issue_update(
        number,
        labels_add=["issuesmith:develop-ready", "scope:milestone"],
    )
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.step == "prepare"
    assert andon.rule_id == "prepare.milestone_parent"
    clone_dir = external_dir / target_slug.split("/")[-1]
    clone_wt = _git(clone_dir, "worktree", "list")
    assert f"issue-{number}-" not in clone_wt.stdout
    assert not _git(target_checkout, "branch", "--list", f"feat/issue-{number}-*").stdout.strip()


def test_prepare_label_fetch_failure_returns_broken_andon(monkeypatch) -> None:
    """refs #7357: forge failures stop prepare as a broken andon."""
    def fail(_issue_number: str) -> list[str]:
        raise RuntimeError("forge unavailable")

    monkeypatch.setattr(develop_prepare, "_issue_labels", fail)
    ctx = StepContext(
        issue_number="7357",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
    )
    result = develop_prepare.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert result.andon.summary == "failed to fetch issue labels: forge unavailable"


def test_broken_acceptance_yaml_stops_at_prepare(host_env) -> None:
    """refs #7258 AC2: invalid Acceptance Criteria YAML blocks prepare (non-repairable)."""
    host, client, env, _slug = host_env
    number = client.issue_create("broken ac yaml", _broken_acceptance_issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "prepare"
    assert "failed to parse the YAML block" in andon.summary
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels


def test_out_of_allow_paths_change_stops_at_verify(host_env) -> None:
    """refs #7258 AC3a: changes outside allow_paths stop at verify with a widen option."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "out_of_scope")
    number = client.issue_create("out of scope", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "verify"
    assert any(opt == "widen:docs/note.md" for opt in andon.options)
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels


def test_unmet_acceptance_contract_stops_at_verify(host_env) -> None:
    """refs #7258 AC3b: missing paths_must_exist paths stop at verify."""
    host, client, env, _slug = host_env
    body = _issue_body(acceptance_yaml="paths_must_exist:\n  - src/missing.py\npaths_must_not_exist: []")
    number = client.issue_create("unmet ac contract", body)
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = next(a for a in open_andons if a.step == "verify")
    assert "ac_contract.paths_must_exist" in andon.summary
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels


def test_verify_passes_without_python_files_using_commands(command_gate_host_env) -> None:
    """Refs sumipan/issuesmith#7788 AC8 — command gates verify a non-Python target."""
    host, client, env, _slug = command_gate_host_env
    _set_fake_engine_mode(host, "command_gate_good")
    number = client.issue_create(
        "command gate verify",
        textwrap.dedent(
            """\
            ```yaml
            target_repo: example/reference-host
            base_branch: main
            allow_paths:
              - src/**
            ```

            ## Task
            Set src/value.txt to 2.
            """
        ),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"


def test_base_conflict_stops_at_verify(host_env) -> None:
    """refs #7258 AC3c: base_freshness blocks merge when origin main conflicts."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "base_conflict")
    number = client.issue_create("base conflict", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    assert any(a.step == "verify" for a in open_andons)
    show = _git(host, "show", "origin/main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 3" in show.stdout
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels


def test_step_modules_import_only_public_issuesmith_modules() -> None:
    line_dir = _LINE_DEV_DIR
    for path in sorted(line_dir.glob("*.py")):
        if path.name in {"__init__.py", "hooks.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def _ok(name: str) -> bool:
            return any(name == allowed or name.startswith(f"{allowed}.") for allowed in _ALLOWED_ISSMITH_IMPORTS)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("issuesmith."):
                        assert _ok(alias.name), f"{path.name}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("issuesmith."):
                    assert _ok(mod), f"{path.name}: {mod}"
                if mod.startswith("ghdag"):
                    pytest.fail(f"{path.name} must not import ghdag ({mod})")


def test_gate_autofix_is_committed_and_merged(host_env, tmp_path: Path) -> None:
    """refs #7408 AC1: an auto-fixed lint violation reaches the merged base."""
    if shutil.which("ruff") is None:
        pytest.skip("ruff is not on PATH; lint auto-fix does not run")
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "autofix_lint")
    number = client.issue_create("autofix line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"
    # The local forge records the PR merge without materialising base, so the
    # merged content is the PR head branch that merge pushed to origin.
    origin = tmp_path / "origin.git"
    refs = subprocess.run(
        [
            "git",
            "--git-dir",
            str(origin),
            "for-each-ref",
            "--format=%(refname)",
            f"refs/heads/feat/issue-{number}-*",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    assert len(refs) == 1, refs
    merged = subprocess.run(
        ["git", "--git-dir", str(origin), "show", f"{refs[0]}:src/feature.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert merged.returncode == 0, merged.stderr
    assert merged.stdout == "VALUE = 2\n"
    subjects = subprocess.run(
        ["git", "--git-dir", str(origin), "log", "--format=%s", f"main..{refs[0]}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()
    assert "Apply gate auto-fixes" in subjects


def test_commit_tracked_changes_is_noop_on_clean_tree(tmp_path: Path) -> None:
    """refs #7408 AC2: no tracked changes -> no commit, untracked files stay untracked."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    from issuesmith.lines.develop.review import _commit_tracked_changes

    assert _commit_tracked_changes(str(repo)) == ""
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before
    status = _git(repo, "status", "--porcelain").stdout
    assert "?? untracked.txt" in status


def test_commit_tracked_changes_commits_tracked_edits_only(tmp_path: Path) -> None:
    """refs #7408: tracked edits are committed as one fixed-subject commit."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    from issuesmith.lines.develop.review import _commit_tracked_changes

    assert _commit_tracked_changes(str(repo)) == ""
    assert _git(repo, "show", "HEAD:src/feature.py").stdout == "VALUE = 2\n"
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "Apply gate auto-fixes"
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert files == ["src/feature.py"]


def _review_step_context(worktree: Path, *, branch: str = "feat/x") -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="test",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch=branch,
    )


def _dispatch_context(worktree: Path, *, branch: str = "feat/x") -> dict[str, str]:
    return {
        "issue_number": "1",
        "base_branch": "main",
        "worktree_path": str(worktree),
        "branch": branch,
        "workflow_name": "issuesmith",
    }


def _bare_origin_with_worktree(
    tmp_path: Path, *, branch: str = "feat/x"
) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    _init_feature_seed(seed)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)],
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "clone", str(origin), str(worktree)],
        check=True,
        capture_output=True,
    )
    _git(worktree, "config", "user.email", "t@example.com")
    _git(worktree, "config", "user.name", "T")
    _git(worktree, "checkout", "-b", branch)
    return origin, worktree


def test_review_blocks_before_gate_when_remote_branch_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/nexus#7400 AC3 — moved remote branch blocks before review gate."""
    from issuesmith.lines.develop import review as develop_review
    from issuesmith.ops.dispatch import map_step_result

    _origin, worktree = _bare_origin_with_worktree(tmp_path)
    (worktree / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "impl")
    _git(worktree, "push", "-u", "origin", "feat/x")

    mover = tmp_path / "mover"
    subprocess.run(
        ["git", "clone", str(_origin), str(mover)],
        check=True,
        capture_output=True,
    )
    _git(mover, "config", "user.email", "t@example.com")
    _git(mover, "config", "user.name", "T")
    _git(mover, "checkout", "feat/x")
    (mover / "remote-only.txt").write_text("x\n", encoding="utf-8")
    _git(mover, "add", "remote-only.txt")
    _git(mover, "commit", "-m", "advance remote")
    _git(mover, "push", "origin", "feat/x")

    gate_calls: list[int] = []
    monkeypatch.setattr(
        "issuesmith.ops.dispatch.run_requires_loop",
        lambda *args, **kwargs: gate_calls.append(1) or 1,
    )
    monkeypatch.setattr(
        "issuesmith.ops.dispatch.get_forge",
        lambda: MagicMock(),
    )
    ctx = _review_step_context(worktree)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_moved"
    assert result.andon.kind == "blocked"
    assert map_step_result(
        result, step_id="review", context=_dispatch_context(worktree)
    ) == 1
    assert gate_calls == []

    fresh = tmp_path / "fresh"
    subprocess.run(
        ["git", "clone", str(_origin), str(fresh)],
        check=True,
        capture_output=True,
    )
    _git(fresh, "config", "user.email", "t@example.com")
    _git(fresh, "config", "user.name", "T")
    _git(fresh, "checkout", "-b", "feat/unpushed")
    unpushed = develop_review.run(
        _review_step_context(fresh, branch="feat/unpushed"),
        StepConfig(),
    )
    assert unpushed.status == "done"
    assert unpushed.markers == ["REVIEW_READY"]


def test_review_repair_rechecks_gate_without_rerunning_branch_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/nexus#7400 AC4 — repair re-runs review gate only, not branch check."""
    from issuesmith.gate_registry import Violation
    from issuesmith.lines.develop import review as develop_review
    from issuesmith.ops.dispatch import map_step_result
    from issuesmith.repair import RequiresResult

    _origin, worktree = _bare_origin_with_worktree(tmp_path)
    (worktree / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "impl")
    _git(worktree, "push", "-u", "origin", "feat/x")

    ls_remote_calls: list[int] = []
    real_git = develop_review._git_in_worktree

    def _counting_git(
        wt: Path, args: list[str], *, timeout: int = develop_review._BRANCH_CHECK_TIMEOUT_SEC
    ):
        if "ls-remote" in args:
            ls_remote_calls.append(1)
        return real_git(wt, args, timeout=timeout)

    monkeypatch.setattr(develop_review, "_git_in_worktree", _counting_git)

    blocking = Violation(
        rule_id="review.review",
        severity="fail",
        message="needs fix",
        location=None,
        auto_fixable=False,
        fix_hint=None,
    )
    eval_calls: list[int] = []

    def _eval_side_effect(*_args, **_kwargs):
        eval_calls.append(1)
        if len(eval_calls) == 1:
            return RequiresResult(blocking=[blocking])
        return RequiresResult(blocking=[])

    step_cfg = StepConfig(
        requires=("review",),
        review=ReviewConfig(
            role="review",
            template="review.md",
            success_status="REVIEW_PASS",
            failure_status="REVIEW_FAILED",
        ),
        repair=RepairConfig(max=1),
    )

    with (
        patch(
            "issuesmith.ops.dispatch._build_requires_gates",
            return_value={"review": MagicMock()},
        ),
        patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
        patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        patch("issuesmith.repair.evaluate_requires", side_effect=_eval_side_effect),
        patch("issuesmith.ops.dispatch._run_repair_step", return_value=None),
        patch("issuesmith.ops.dispatch.get_forge", return_value=MagicMock()),
    ):
        ctx = _review_step_context(worktree)
        ready = develop_review.run(ctx, step_cfg)
        assert ready.markers == ["REVIEW_READY"]
        assert (
            map_step_result(
                ready,
                step_id="review",
                context=_dispatch_context(worktree),
                step_cfg=step_cfg,
            )
            == 0
        )

    assert len(ls_remote_calls) == 1
    assert len(eval_calls) == 2


@pytest.mark.parametrize(
    "git_side_effect",
    [
        pytest.param("rev_parse_fail", id="rev_parse_fail"),
        pytest.param("ls_remote_fail", id="ls_remote_fail"),
        pytest.param("timeout", id="timeout"),
        pytest.param("invalid_output", id="invalid_output"),
    ],
)
def test_review_returns_broken_andon_when_branch_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_side_effect: str,
) -> None:
    """Refs sumipan/nexus#7400 AC5 — branch check failures become broken andon."""
    from issuesmith.lines.develop import review as develop_review

    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/x")
    ctx = _review_step_context(repo)

    def _runner(wt: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if git_side_effect == "rev_parse_fail":
            return subprocess.CompletedProcess(args, 1, "", "git failed")
        if git_side_effect == "ls_remote_fail":
            if args[:1] == ["rev-parse"]:
                return subprocess.CompletedProcess(args, 0, "a" * 40, "")
            return subprocess.CompletedProcess(args, 1, "", "remote failed")
        if git_side_effect == "timeout":
            if args[:1] == ["rev-parse"]:
                return subprocess.CompletedProcess(args, 0, "a" * 40, "")
            raise subprocess.TimeoutExpired("git", develop_review._BRANCH_CHECK_TIMEOUT_SEC)
        if args[:1] == ["rev-parse"]:
            return subprocess.CompletedProcess(args, 0, "a" * 40, "")
        return subprocess.CompletedProcess(args, 0, "not-a-remote-line", "")

    monkeypatch.setattr(develop_review, "_git_in_worktree", _runner)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_check_failed"
    assert result.markers != ["REVIEW_READY"]


@pytest.mark.parametrize(
    "git_side_effect",
    [
        pytest.param("invalid_remote_sha", id="invalid_remote_sha"),
        pytest.param("short_remote_sha", id="short_remote_sha"),
        pytest.param("wrong_remote_ref", id="wrong_remote_ref"),
        pytest.param("invalid_local_sha", id="invalid_local_sha"),
    ],
)
def test_review_branch_check_invalid_refs_not_branch_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_side_effect: str,
) -> None:
    """Refs sumipan/nexus#7400 — malformed ls-remote output is branch_check_failed."""
    from issuesmith.lines.develop import review as develop_review

    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/x")
    ctx = _review_step_context(repo)

    def _runner(wt: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if args[:1] == ["rev-parse"]:
            sha = "ghij" if git_side_effect == "invalid_local_sha" else "a" * 40
            return subprocess.CompletedProcess(args, 0, sha, "")
        if git_side_effect == "invalid_remote_sha":
            return subprocess.CompletedProcess(
                args, 0, "not-a-sha\trefs/heads/feat/x", ""
            )
        if git_side_effect == "short_remote_sha":
            return subprocess.CompletedProcess(
                args, 0, "def5678\trefs/heads/feat/x", ""
            )
        if git_side_effect == "wrong_remote_ref":
            return subprocess.CompletedProcess(
                args, 0, f"{'b' * 40}\trefs/heads/other", ""
            )
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(develop_review, "_git_in_worktree", _runner)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_check_failed"
    assert result.andon.rule_id != "review.branch_moved"


def test_review_dispatch_missing_values_uses_contract(capsys) -> None:
    """refs #8140 — review dispatch without key=value uses MISSING_ARGUMENT."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(["dispatch"]) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[MISSING_ARGUMENT]:")


def test_review_unknown_command_uses_contract(capsys) -> None:
    """refs #8140 — review rejects unknown subcommands with UNKNOWN_COMMAND."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(["unknown"]) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[UNKNOWN_COMMAND]:")


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["dispatch", "invalid"], "INVALID_VALUE"),
        (["dispatch", "worktree_path=/tmp/example"], "MISSING_ARGUMENT"),
        (
            [
                "dispatch",
                "worktree_path=/tmp/example",
                "issue_number=invalid",
                "base_branch=main",
            ],
            "INVALID_VALUE",
        ),
        (
            [
                "dispatch",
                "worktree_path=/tmp/example",
                "issue_number=8140",
            ],
            "MISSING_ARGUMENT",
        ),
    ],
)
def test_review_invalid_dispatch_context_uses_contract(
    args: list[str], code: str, capsys
) -> None:
    """Review dispatch input errors must not leak Python exceptions."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(args) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith(f"error[{code}]:")
    assert "Traceback" not in err


def test_cli_dispatch_raises_broken_andon_when_commit_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refs #7408 AC3: commit failure -> broken andon with git stderr, no execv."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-refused >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    from issuesmith.lines.develop import review as develop_review

    captured: list = []
    execv_calls: list = []

    def _fake_map(result, *, step_id, context):
        captured.append((result, step_id, context))
        return 1

    monkeypatch.setattr(develop_review, "map_step_result", _fake_map)
    monkeypatch.setattr(develop_review.os, "execv", lambda *a, **k: execv_calls.append(a))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review",
            "dispatch",
            "issue_number=1",
            f"worktree_path={repo}",
            "base_branch=main",
            "branch=feat/x",
        ],
    )
    assert develop_review._cli_dispatch() == 1
    assert execv_calls == []
    assert len(captured) == 1
    result, step_id, _context = captured[0]
    assert step_id == "review"
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "hook-refused" in result.andon.summary


def test_reference_config_passes_config_show() -> None:
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(_PACKAGE_FILES / "issuesmith.yaml"),
    }
    proc = subprocess.run(
        ["python3", "-m", "issuesmith", "config", "show"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    steps = set(payload.get("steps") or {})
    assert steps == {"verify", "prepare", "review", "merge", "implement", "repair"}


@pytest.fixture
def develop_hooks_forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Local forge + reference develop config for develop_hooks tests (nexus#7150)."""
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_PACKAGE_FILES / "issuesmith.yaml"))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    yield client
    reset_config_cache()


def _ensure_issue_number(client, number: int) -> None:
    while True:
        n = client.issue_create("padding", "")
        if n >= number:
            return


def _comment_count(client, number: int) -> int:
    return len(client.get_issue_comments(number))


def test_develop_hooks_machine_readable_record_matches_human_body(develop_hooks_forge) -> None:
    """Refs #8076 AC4."""
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    lines = ["line-%d" % i for i in range(31)]
    long_stderr = "\n".join(lines + ["x" * 1600])
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(
        failure_class=FailureClass.TIMEOUT,
        engine=None,
        stderr_path=None,
    )
    before = _comment_count(client, 42)
    DevelopLineHooks().on_task_failure("u-hook", task, 1, long_stderr, metrics)
    assert _comment_count(client, 42) == before + 1
    body = client.get_issue_comments(42)[-1]["body"]
    assert COMMENT_MARKER in body
    assert "python3 -m issuesmith resume 42 --from verify --handler develop" in body
    assert "RECOVERY:" in body
    records = parse_records(body)
    assert len(records) == 1
    record = records[0]
    assert record["task"] == "u-hook"
    assert record["step"] == "verify"
    assert record["returncode"] == 1
    assert record["failure_class"] == FailureClass.TIMEOUT.value
    expected_tail = _stderr_tail(long_stderr)
    assert record["stderr_tail"] == expected_tail


def test_develop_hooks_comments_once_on_line_task_failure(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    assert client.issue_get(42, fields=["number"])["number"] == 42
    before = _comment_count(client, 42)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("task-uuid-1", task, 1, "boom", metrics)
    assert _comment_count(client, 42) == before + 1
    body = client.get_issue_comments(42)[-1]["body"]
    assert "<!-- issuesmith-task-failure -->" in body
    assert "verify" in body
    assert "boom" in body
    assert "python3 -m issuesmith resume 42 --from verify --handler develop" in body


def test_develop_hooks_parses_generation_key(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42:3",
        annotations={"step_name": "implement"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("uuid-g", task, 2, "err", metrics)
    assert _comment_count(client, 42) == before + 1


def test_develop_hooks_ignores_non_line_task(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    hooks = DevelopLineHooks()
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    for key in (None, "other:develop:42", "issuesmith:develop:abc"):
        task = SimpleNamespace(idempotency_key=key, annotations={})
        hooks.on_task_failure("u", task, 1, "x", metrics)
    assert _comment_count(client, 42) == before


_DAG_HOOK_METHODS = (
    "on_task_start",
    "on_task_success",
    "on_task_failure",
    "on_task_rejected",
    "on_task_dep_failed",
    "on_task_empty_result",
    "on_task_cancelled",
    "on_task_progress",
    "on_shutdown",
    "check_rejected",
    "check_pipeline_status",
    "check_promote_target",
)


def test_develop_hooks_module_loads_declared_hooks_class() -> None:
    """Refs sumipan/issuesmith#8061 AC1."""
    import issuesmith.lines.develop.hooks as hook_mod

    assert hook_mod.HOOKS_CLASS is DevelopLineHooks
    hooks = hook_mod.HOOKS_CLASS()
    assert type(hooks).__name__ == "DevelopLineHooks"
    for name in _DAG_HOOK_METHODS:
        assert callable(getattr(hooks, name)), name


def test_develop_hooks_parse_line_key_accepts_configured_workflows() -> None:
    """Refs sumipan/issuesmith#8061 AC2."""
    namespaces = {"issuesmith", "bump"}
    assert parse_line_key("issuesmith:develop:42", namespaces) == ("develop", 42)
    assert parse_line_key("bump:bump:43:2", namespaces) == ("bump", 43)
    assert parse_line_key("factory:develop:42", namespaces) is None
    assert parse_line_key("issuesmith:develop:ff", namespaces) is None
    assert parse_line_key("issuesmith:develop", namespaces) is None
    assert parse_line_key(42, namespaces) is None


def test_develop_hooks_comment_includes_engine_and_optional_stderr_path() -> None:
    """Refs sumipan/issuesmith#8061 AC4."""
    minimal = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=None,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert "- engine: `-`" in minimal
    assert "stderr path" not in minimal
    full = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=None,
        stderr_text="",
        engine="codex",
        stderr_path="stderr/u/run-r0.log",
    )
    assert "- engine: `codex`" in full
    assert "- stderr path: `stderr/u/run-r0.log`" in full


def test_develop_hooks_timeout_comment_adds_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC5."""
    body = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=124,
        failure_class=FailureClass.TIMEOUT.value,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert body.count("RECOVERY:") == 1
    assert "task time limit" in body
    assert "worktree branch" in body


def test_develop_hooks_interactive_prompt_comment_adds_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC6."""
    body = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=FailureClass.INTERACTIVE_PROMPT.value,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert body.count("RECOVERY:") == 1
    assert "non-interactive" in body
    assert "do not switch engines" in body


def test_develop_hooks_other_failure_omits_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC7."""
    for failure_class in (None, FailureClass.ENGINE_ERROR.value):
        body = format_failure_comment(
            issue=1,
            handler="develop",
            step="verify",
            task_uuid="u1",
            returncode=1,
            failure_class=failure_class,
            stderr_text="",
            engine=None,
            stderr_path=None,
        )
        assert "RECOVERY:" not in body


def test_develop_hooks_swallows_forge_error(develop_hooks_forge, monkeypatch, capsys) -> None:
    """Refs sumipan/issuesmith#8061 AC8."""
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    client.issue_comment = MagicMock(side_effect=RuntimeError("forge-down"))
    monkeypatch.setattr("issuesmith.lines.develop.hooks.get_forge", lambda: client)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("u", task, 1, "stderr", metrics)
    assert _comment_count(client, 42) == before
    err = capsys.readouterr().err
    assert "failure comment failed" in err


@pytest.fixture
def develop_hooks_minimal_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """issuesmith.yaml with label_namespace only (no observe.workflows). Refs #8061 AC9."""
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    config_path = tmp_path / "issuesmith.yaml"
    config_path.write_text(
        yaml.safe_dump({"repo": "example/reference-host", "label_namespace": "issuesmith"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(config_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    yield client
    reset_config_cache()


def test_develop_hooks_without_observe_workflows_uses_label_namespace(
    develop_hooks_minimal_config,
) -> None:
    """Refs sumipan/issuesmith#8061 AC9."""
    client = develop_hooks_minimal_config
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    metrics = SimpleNamespace(failure_class=None, engine="shell", stderr_path=None)
    DevelopLineHooks().on_task_failure(
        "u-line",
        SimpleNamespace(
            idempotency_key="issuesmith:develop:42",
            annotations={"step_name": "implement"},
        ),
        1,
        "impl failed",
        metrics,
    )
    DevelopLineHooks().on_task_failure(
        "u-gen",
        SimpleNamespace(
            idempotency_key="issuesmith:develop:42:2",
            annotations={"step_name": "verify"},
        ),
        2,
        "verify failed",
        metrics,
    )
    hooks = DevelopLineHooks()
    bad_metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    for key in ("factory:develop:42", "issuesmith:develop:xy"):
        hooks.on_task_failure(
            "u-bad",
            SimpleNamespace(idempotency_key=key, annotations={}),
            1,
            "x",
            bad_metrics,
        )
    assert _comment_count(client, 42) == before + 2


def _shell_task(
    host: Path,
    *,
    uuid: str,
    exit_code: int,
    idempotency_key: str,
    step_name: str | None = None,
    result_name: str | None = None,
) -> dict:
    jobs = host / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    order = jobs / f"order-{uuid}.md"
    if exit_code == 0:
        order.write_text(f"exec /bin/sh -c 'exit {exit_code}'\n", encoding="utf-8")
    else:
        order.write_text(
            f"exec /bin/sh -c 'echo {uuid} failed >&2; exit {exit_code}'\n",
            encoding="utf-8",
        )
    record: dict = {
        "uuid": uuid,
        "command": f"bash -o pipefail {order}",
        "idempotency_key": idempotency_key,
    }
    if result_name is not None:
        record["result_path"] = f"jobs/{result_name}"
    annotations: dict[str, str] = {}
    if step_name is not None:
        annotations["step_name"] = step_name
    if annotations:
        record["annotations"] = annotations
    return record


def test_develop_hooks_cli_routes_failures_to_matching_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#8061 AC3."""
    issue_n = 120
    issue_m = 121
    issue_k = 122
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    host = tmp_path / "host"
    (host / "jobs" / "done").mkdir(parents=True)
    config_src = yaml.safe_load((_PACKAGE_FILES / "issuesmith.yaml").read_text(encoding="utf-8"))
    config_src["observe"] = {"workflows": [{"name": "bump", "label_namespace": "bump"}]}
    config_path = tmp_path / "issuesmith.yaml"
    config_path.write_text(yaml.safe_dump(config_src), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(forge_root),
        "ISSUESMITH_CONFIG": str(config_path),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("GITHUB_TOKEN", None)
    env.pop("GH_TOKEN", None)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(config_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    for number in (issue_n, issue_m, issue_k):
        _ensure_issue_number(client, number)
    for number in (issue_n, issue_m, issue_k):
        assert client.issue_get(number, fields=["number"])["number"] == number
    before_n = _comment_count(client, issue_n)
    before_m = _comment_count(client, issue_m)
    before_k = _comment_count(client, issue_k)
    records = [
        _shell_task(
            host,
            uuid="ac3-ok",
            exit_code=0,
            idempotency_key=f"issuesmith:develop:{issue_n}",
        ),
        _shell_task(
            host,
            uuid="ac3-n-fail",
            exit_code=1,
            idempotency_key=f"issuesmith:develop:{issue_n}:2",
            step_name="verify",
        ),
        _shell_task(
            host,
            uuid="ac3-m-fail",
            exit_code=1,
            idempotency_key=f"bump:bump:{issue_m}",
            step_name="prepare",
        ),
        _shell_task(
            host,
            uuid="ac3-k-skip",
            exit_code=1,
            idempotency_key=f"other:develop:{issue_k}",
        ),
    ]
    exec_path = host / "jobs" / "exec.jsonl"
    exec_path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    _run_dag_once(
        env,
        host,
        hook_modules=[
            "issuesmith.lines.develop.hooks",
            "develop_line_stop_hooks",
        ],
    )
    done_dir = host / "jobs" / "done"
    assert ghdag_done.interpret_done(ghdag_done.read_done_content(done_dir, "ac3-ok")) == "success"
    for failed in ("ac3-n-fail", "ac3-m-fail", "ac3-k-skip"):
        assert ghdag_done.interpret_done(ghdag_done.read_done_content(done_dir, failed)) != "success"
    assert _comment_count(client, issue_n) == before_n + 1
    assert _comment_count(client, issue_m) == before_m + 1
    assert _comment_count(client, issue_k) == before_k
    body_n = client.get_issue_comments(issue_n)[-1]["body"]
    body_m = client.get_issue_comments(issue_m)[-1]["body"]
    assert COMMENT_MARKER in body_n
    assert "stderr/" in body_n
    assert f"resume {issue_n} --from verify --handler develop" in body_n
    assert f"resume {issue_m} --from prepare --handler bump" in body_m
    reset_config_cache()


_EXPECTED_EXTRACT_PATHS = frozenset(
    {
        "issuesmith.yaml",
        "workflows/issuesmith.yml",
        "workflows/develop/templates/prepare.md",
        "workflows/develop/templates/implement.md",
        "workflows/develop/templates/verify.md",
        "workflows/develop/templates/review.md",
        "workflows/develop/templates/merge.md",
        "workflows/develop/prompts/implement.md",
        "workflows/develop/prompts/review.md",
    }
)


@pytest.fixture(scope="module")
def built_wheel_site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the wheel once (offline, no build isolation) and install it to a target dir."""
    tmp_path = tmp_path_factory.mktemp("wheel")
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(_REPO_ROOT),
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(wheel_dir),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    wheels = sorted(wheel_dir.glob("issuesmith-*.whl"))
    assert len(wheels) == 1, wheels
    install_root = tmp_path / "site"
    install_root.mkdir()
    ins = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            str(wheels[0]),
            "--no-deps",
            "--target",
            str(install_root),
        ],
        capture_output=True,
        text=True,
    )
    assert ins.returncode == 0, ins.stderr
    return install_root


def test_built_wheel_imports_reference_line_modules(tmp_path: Path, built_wheel_site: Path) -> None:
    """refs #7197 AC1: wheel install exposes packaged develop-line modules."""
    install_root = built_wheel_site
    install_str = str(install_root.resolve())
    script = textwrap.dedent(
        f"""\
        import issuesmith
        from pathlib import Path
        root = Path({install_str!r}).resolve()
        pkg = Path(issuesmith.__file__).resolve()
        assert str(root) in str(pkg), (root, pkg)
        from issuesmith.lines.develop import hooks, implement, merge, prepare, review, verify
        assert hasattr(hooks, "DevelopLineHooks")
        """
    )
    (tmp_path / "outside").mkdir()
    probe = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path / "outside",
        env={**os.environ, "PYTHONPATH": str(install_root)},
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr + probe.stdout


def test_built_wheel_extract_line_writes_all_files(tmp_path: Path, built_wheel_site: Path) -> None:
    """refs #7197 AC2: extract-line from wheel writes nine wiring files."""
    install_root = built_wheel_site
    dest = tmp_path / "extracted"
    (tmp_path / "cwd").mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "extract-line", "develop", str(dest)],
        cwd=tmp_path / "cwd",
        env={**os.environ, "PYTHONPATH": str(install_root)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    paths = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    assert paths == _EXPECTED_EXTRACT_PATHS
    for rel in _EXPECTED_EXTRACT_PATHS:
        assert (dest / rel).is_file(), rel


def test_extract_line_refuses_existing_file(tmp_path: Path) -> None:
    """refs #7197 AC7: extract-line refuses to overwrite existing wiring."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    before = (dest / "issuesmith.yaml").read_text(encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "extract-line", "develop", str(dest)],
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1, proc.stderr
    assert "error[CONFLICT]" in proc.stderr
    assert (dest / "issuesmith.yaml").read_text(encoding="utf-8") == before
    file_count = sum(1 for path in dest.rglob("*") if path.is_file())
    assert file_count == len(_EXPECTED_EXTRACT_PATHS)


def test_extract_line_rejects_unknown_line(tmp_path: Path) -> None:
    """refs #7197 AC8: unknown line name is INVALID_VALUE with develop hint."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "issuesmith",
            "config",
            "extract-line",
            "nosuch",
            str(tmp_path / "out"),
        ],
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2, proc.stderr
    assert "error[INVALID_VALUE]" in proc.stderr
    assert f"lines: {', '.join(LINES)}" in proc.stderr


def test_repository_has_no_legacy_workflows_develop_tree() -> None:
    """refs #7197 AC10: reference line wiring is not duplicated under workflows/develop."""
    assert not (_REPO_ROOT / "workflows" / "develop").exists()


def test_merge_step_rebumps_once_then_merges(tmp_path: Path, monkeypatch) -> None:
    """refs #7398 AC8: merge step rebump once then merges when PR becomes mergeable."""
    from unittest.mock import MagicMock

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    state_calls: list[str] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append("state")
        if len(state_calls) == 1:
            return {"mergeable": "CONFLICTING"}
        return {"mergeable": "MERGEABLE"}

    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda _client, _repo, pr: merge_calls.append(pr),
    )
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 42)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: MagicMock())
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(status="rebumped"),
    )
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)

    ctx = StepContext(
        issue_number="7398",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7398-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert len(state_calls) == 2
    assert merge_calls == [42]


def test_same_repo_merge_uses_publish_metadata(tmp_path: Path, monkeypatch) -> None:
    """refs sumipan/nexus#8011 — merge pr_create uses publish metadata (same repo)."""
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs import pr_title_and_body

    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    issue = 7
    pr_repo = "example/host"
    issue_repo = pr_repo
    title, body = pr_title_and_body(issue, pr_repo, issue_repo)
    captured: dict[str, str] = {}

    def record_create(*, title: str, body: str, **_kwargs: object) -> str:
        captured["title"] = title
        captured["body"] = body
        return "https://example/pull/1"

    client = MagicMock()
    client.pr_create = record_create
    locate = iter([None, 11])

    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda _w: "")
    monkeypatch.setattr(develop_merge, "_bump_before_publish", lambda *_a, **_k: "")
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "sha")
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "url")
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "write_result", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    from types import SimpleNamespace

    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=True,
            root=Path("."),
            language=lang,
        ),
    )

    ctx = StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        target_repo=pr_repo,
        issue_repo=issue_repo,
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert captured["title"] == title
    assert captured["body"] == body


def test_cross_repo_merge_uses_publish_metadata(tmp_path: Path, monkeypatch) -> None:
    """refs sumipan/nexus#8011 — merge pr_create uses publish metadata (cross repo)."""
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs import pr_title_and_body

    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    issue = 7
    pr_repo = "sumipan/issuesmith"
    issue_repo = "example/host"
    title, body = pr_title_and_body(issue, pr_repo, issue_repo)
    captured: dict[str, str] = {}

    def record_create(*, title: str, body: str, **_kwargs: object) -> str:
        captured["title"] = title
        captured["body"] = body
        return "https://example/pull/2"

    client = MagicMock()
    client.pr_create = record_create
    locate = iter([None, 12])

    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda _w: "")
    monkeypatch.setattr(develop_merge, "_bump_before_publish", lambda *_a, **_k: "")
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "sha")
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "url")
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "write_result", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    from types import SimpleNamespace

    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=False,
            root=Path("."),
            language=lang,
            paths=get_config().paths,
        ),
    )

    ctx = StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path=".claude/external/issuesmith",
        target_repo=pr_repo,
        issue_repo=issue_repo,
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7-cross",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert captured["title"] == title
    assert captured["body"] == body


def test_merge_step_andons_when_rebump_not_bump_only(tmp_path: Path, monkeypatch) -> None:
    """refs #7398 AC9: not_bump_only rebump keeps blocked andon without merge."""
    from unittest.mock import MagicMock

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "CONFLICTING"},
    )
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no merge")))
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: MagicMock())
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(
            status="not_bump_only", conflict_files=("src/x.py",), detail=""
        ),
    )

    ctx = StepContext(
        issue_number="7398",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7398-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "src/x.py" in result.andon.summary


def _implement_ctx(worktree: Path, **overrides: str) -> StepContext:
    defaults = {
        "issue_number": "7401",
        "base_branch": "main",
        "handler_name": "develop",
        "is_cross_repo": "false",
        "target_clone_path": "",
        "source": "test",
        "workflow_name": "develop",
        "m1_result_filename": "",
        "m1r_result_filename": "",
        "worktree_path": str(worktree),
        "branch": "feat/implement-ac",
        "target_repo": "example/reference-host",
        "allow_paths": "- src/**",
    }
    defaults.update(overrides)
    return StepContext(**defaults)


def _init_implement_repo(repo: Path, tmp_path: Path) -> None:
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "--bare", str(repo), str(origin)],
        check=True,
        capture_output=True,
    )
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "fetch", "origin")
    _git(repo, "checkout", "-b", "feat/implement-ac")


def _patch_implement_template_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmpl_dir: Path,
) -> None:
    from issuesmith.lines.develop import implement as develop_implement

    cfg = get_config()
    paths = replace(cfg.paths, template_dir=tmpl_dir)
    monkeypatch.setattr(
        develop_implement,
        "get_config",
        lambda: replace(cfg, paths=paths),
    )


def test_implement_pre_llm_gate_stops_before_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC1 — pre_llm gate blocks before run_order."""
    from issuesmith.engine import OrderRun
    from issuesmith.gate_registry import Violation
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    run_calls: list[str] = []
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: run_calls.append("called") or OrderRun(0, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "pre_llm_violations",
        lambda *_a, **_k: [
            Violation(
                rule_id="scope_breadth.too_large",
                severity="fail",
                message="scope too large",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )
        ],
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(
            issue_get=lambda *_a, **_k: {"body": "design body"}
        ),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", requires=("scope_breadth",), template="implement.md"),
    )
    assert run_calls == []
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.options == ["split", "reject"]


def test_implement_failure_status_line_is_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC2 — standalone failure marker is broken andon."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/feature.py")
    _git(repo, "commit", "-m", "impl")
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("do work\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: OrderRun(
            0, "PIPELINE_STATUS: IMPL_FAILED\n", ("IMPL_FAILED",)
        ),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "IMPL_FAILED" in result.andon.summary


def test_implement_nonzero_exit_with_commit_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC3 — nonzero exit with commits yields IMPL_DONE."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/feature.py")
    _git(repo, "commit", "-m", "impl")
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("do work\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: OrderRun(1, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert result.status == "done"
    assert result.markers == ["IMPL_DONE"]


def test_implement_order_receives_step_context_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC5 — template gets StepContext fields."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text(
        "base=${base_branch}\ntarget=${target_repo}\n",
        encoding="utf-8",
    )
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    captured: list[str] = []

    def _capture_order(_role, order, **_kwargs):
        captured.append(order)
        return OrderRun(1, "", ())

    monkeypatch.setattr(develop_implement, "run_order", _capture_order)
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    develop_implement.run(
        _implement_ctx(repo, base_branch="develop", target_repo="example/other"),
        StepConfig(module="", template="implement.md"),
    )
    assert captured
    assert "base=develop" in captured[0]
    assert "target=example/other" in captured[0]


def test_implement_order_receives_issue_body_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optional issue_body_file variable contains the body and is cleaned up."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text(
        "body=${issue_body_file}\n",
        encoding="utf-8",
    )
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    captured_path: list[Path] = []

    def _capture_order(_role, order, **_kwargs):
        path = Path(order.removeprefix("body=").strip())
        assert path.read_text(encoding="utf-8") == "design body"
        captured_path.append(path)
        return OrderRun(1, "", ())

    monkeypatch.setattr(develop_implement, "run_order", _capture_order)
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(
            issue_get=lambda *_a, **_k: {"body": "design body"}
        ),
    )
    develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert captured_path
    assert not captured_path[0].exists()


def test_implement_undefined_template_variable_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#7401 AC6 — undefined template variable is broken andon."""
    from issuesmith.engine import OrderRun
    from issuesmith.lines.develop import implement as develop_implement

    repo = tmp_path / "repo"
    _init_implement_repo(repo, tmp_path)
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    (tmpl_dir / "implement.md").write_text("${no_such_var}\n", encoding="utf-8")
    _patch_implement_template_dir(monkeypatch, tmpl_dir)
    monkeypatch.setattr(develop_implement, "pre_llm_violations", lambda *_a, **_k: [])
    run_calls: list[str] = []
    monkeypatch.setattr(
        develop_implement,
        "run_order",
        lambda *_a, **_k: run_calls.append("called") or OrderRun(0, "", ()),
    )
    monkeypatch.setattr(
        develop_implement,
        "get_forge",
        lambda: MagicMock(issue_get=lambda *_a, **_k: {"body": ""}),
    )
    result = develop_implement.run(
        _implement_ctx(repo),
        StepConfig(module="", template="implement.md"),
    )
    assert run_calls == []
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "no_such_var" in result.andon.summary


def test_merge_step_generic_merge_error_stays_broken(tmp_path: Path, monkeypatch) -> None:
    """refs #7398: only 405 / base-modified merge errors trigger a rebump."""
    from unittest.mock import MagicMock

    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"}
    )

    def _boom(*_a, **_k):
        raise RuntimeError("403 Forbidden")

    rebump_calls: list[object] = []
    monkeypatch.setattr(develop_merge, "merge_pr", _boom)
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: MagicMock())
    monkeypatch.setattr(
        develop_merge, "rebump_onto_base", lambda *a, **_k: rebump_calls.append(a)
    )

    ctx = StepContext(
        issue_number="7398",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7398-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "403 Forbidden" in result.andon.summary
    assert rebump_calls == []


def test_merge_step_bumps_version_on_publish(cross_repo_other_target_env) -> None:
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    main_before = _git(target_checkout, "rev-parse", "main").stdout.strip()
    number = client.issue_create(
        "bump on publish",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    subjects = _git(
        target_checkout, "log", "--format=%s", f"{main_before}..main"
    ).stdout.splitlines()
    bump_subjects = [s for s in subjects if s.startswith(BUMP_SUBJECT_PREFIX)]
    pyproject = _git(target_checkout, "show", "main:pyproject.toml")
    assert pyproject.returncode == 0, pyproject.stderr
    assert 'version = "0.0.0"' not in pyproject.stdout
    assert len(bump_subjects) == 1


def test_merge_step_skips_bump_when_policy_none(
    cross_repo_other_target_env,
) -> None:
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    cfg_path = host / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["version"] = {"policy": "none"}
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    reset_config_cache()
    main_before = _git(target_checkout, "rev-parse", "main").stdout.strip()
    number = client.issue_create(
        "no bump on publish",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    subjects = _git(
        target_checkout, "log", "--format=%s", f"{main_before}..main"
    ).stdout.splitlines()
    bump_subjects = [s for s in subjects if s.startswith(BUMP_SUBJECT_PREFIX)]
    assert bump_subjects == []
    pyproject = _git(target_checkout, "show", "main:pyproject.toml")
    assert 'version = "0.0.0"' in pyproject.stdout


def test_merge_step_does_not_bump_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    seed = tmp_path / "seed"
    worktree = tmp_path / "wt"
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "pyproject.toml").write_text("[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8")
    _git(seed, "add", "pyproject.toml")
    _git(seed, "commit", "-m", "init")
    subprocess.run(["git", "clone", "--bare", str(seed), str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(worktree)], check=True, capture_output=True)
    _git(worktree, "config", "user.email", "t@example.com")
    _git(worktree, "config", "user.name", "T")
    _git(worktree, "fetch", "origin", "main")
    _git(worktree, "checkout", "-b", "feat", "origin/main")
    _git(worktree, "commit", "--allow-empty", "-m", f"{BUMP_SUBJECT_PREFIX}0.0.1")
    run_calls: list[object] = []
    monkeypatch.setattr(develop_merge, "run_bump", lambda *_a, **_k: run_calls.append(1))
    assert develop_merge._bump_before_publish(worktree, "main", target_differs=True) == ""
    assert run_calls == []


def _patch_merge_run_stubs(monkeypatch: pytest.MonkeyPatch, develop_merge, worktree: Path) -> None:
    from unittest.mock import MagicMock

    if not (worktree / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(worktree)],
            check=True,
            capture_output=True,
        )
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 42)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: MagicMock())
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda *_a, **_k: "")


def test_merge_step_waits_while_mergeable_unknown(tmp_path: Path, monkeypatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    states = iter(
        [
            {"mergeable": "UNKNOWN"},
            {"mergeable": "UNKNOWN"},
            {"mergeable": "MERGEABLE"},
        ]
    )
    state_calls: list[int] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append(1)
        return next(states)

    sleeps: list[float] = []
    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    monkeypatch.setattr(develop_merge, "_sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert len(state_calls) == 3
    assert sleeps == [3.0, 3.0]


def test_merge_step_merges_when_unknown_but_merge_tree_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.merge import LocalMergeVerifyResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    state_calls: list[int] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append(1)
        return {"mergeable": "UNKNOWN"}

    merge_calls: list[int] = []
    verify_calls: list[int] = []
    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: merge_calls.append(1))
    monkeypatch.setattr(
        develop_merge,
        "verify_local_merge",
        lambda *_a, **_k: verify_calls.append(1)
        or LocalMergeVerifyResult("CLEAN", True, None, None, str(worktree)),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert len(state_calls) == 5
    assert verify_calls == [1]
    assert merge_calls == [1]


def test_merge_step_andons_when_unknown_and_merge_tree_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.merge import LocalMergeVerifyResult
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "UNKNOWN"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "verify_local_merge",
        lambda *_a, **_k: LocalMergeVerifyResult("CONFLICT", False, None, None, str(worktree)),
    )
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: merge_calls.append(1),
    )
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(
            status="not_bump_only", conflict_files=("src/x.py",), detail=""
        ),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "src/x.py" in result.andon.summary
    assert merge_calls == []


def test_merge_step_rebumps_until_mergeable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    states = iter(
        [
            {"mergeable": "CONFLICTING"},
            {"mergeable": "CONFLICTING"},
            {"mergeable": "MERGEABLE"},
        ]
    )
    rebump_calls: list[int] = []
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: next(states),
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1) or RebumpResult(status="rebumped"),
    )
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: merge_calls.append(1),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert len(rebump_calls) == 2
    assert merge_calls == [1]


def test_merge_step_andons_after_rebump_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(develop_merge, "_STATE_WAIT_ATTEMPTS", 5)
    monkeypatch.setattr(develop_merge, "_STATE_WAIT_SECONDS", 0)
    monkeypatch.setattr(develop_merge, "_REBUMP_MAX", 2)
    rebump_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "CONFLICTING"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1) or RebumpResult(status="rebumped"),
    )
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no merge")),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert len(rebump_calls) == 2
    assert "rebumped 2 time(s)" in result.andon.summary


def test_merge_step_retries_merge_after_base_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[int] = []
    rebump_calls: list[int] = []

    def fake_merge_pr(_client, _repo, _pr) -> None:
        merge_calls.append(1)
        if len(merge_calls) == 1:
            raise RuntimeError("405 Base branch was modified")

    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", fake_merge_pr)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert merge_calls == [1, 1]
    assert rebump_calls == []


def _result_comment_lines(comments: list[str]) -> list[str] | None:
    from issuesmith.verbs.finalize import RESULT_MARKER

    for body in comments:
        if body.lstrip().startswith(RESULT_MARKER):
            return body.splitlines()
    return None


def _merge_step_ctx(worktree: Path, issue_number: str) -> StepContext:
    return StepContext(
        issue_number=issue_number,
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        m1_result_filename="",
        m1r_result_filename="",
        worktree_path=str(worktree),
        branch=f"feat/issue-{issue_number}-test",
    )


def test_merge_step_writes_result_comment(host_env) -> None:
    """Refs #7964 — merge step writes the issuesmith result marker comment."""
    from issuesmith.verbs.finalize import RESULT_MARKER, read_result

    host, client, env, slug = host_env
    number = client.issue_create("result comment", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"
    lines = _result_comment_lines(_issue_comments(client, number))
    assert lines is not None
    assert lines[0].strip() == RESULT_MARKER
    assert lines[1].startswith("target_repo: ")
    assert lines[2].startswith("pr: ")
    assert lines[3].startswith("merge_commit: ")
    assert lines[4].startswith("version: ")
    parsed = read_result(client, number)
    assert parsed is not None
    assert parsed["target_repo"] == slug
    assert parsed["pr"].startswith("https://")


def test_merge_step_result_comment_not_duplicated_on_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — rerunning merge does not duplicate the result comment."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import RESULT_MARKER

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("rerun", "b")
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "https://example/pull/1")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "abc")
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    ctx = _merge_step_ctx(worktree, str(number))
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    marked = [
        body
        for body in _issue_comments(forge, number)
        if body.lstrip().startswith(RESULT_MARKER)
    ]
    assert len(marked) == 1


def test_merge_step_writes_result_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — result comment is posted while the issue is still open."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("order", "b")
    states: list[str] = []
    real_comment = forge.issue_comment

    def tracking_comment(issue: int, body: str):
        states.append(forge.issue_get(issue, fields=["state"])["state"])
        return real_comment(issue, body)

    forge.issue_comment = tracking_comment  # type: ignore[method-assign]
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "-")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "-")
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "-")
    ctx = _merge_step_ctx(worktree, str(number))
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    assert states == ["OPEN"]


def test_merge_step_closes_when_result_comment_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — merge still closes the issue when write_result raises."""
    from issuesmith.lines.develop import merge as develop_merge

    closed: list[int] = []
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(
        develop_merge,
        "write_result",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("fail")),
    )
    monkeypatch.setattr(develop_merge, "close_issue", lambda _c, n: closed.append(n))
    ctx = _merge_step_ctx(worktree, "7964")
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert closed == [7964]


def test_no_pr_target_writes_result_comment(no_pr_target_env) -> None:
    """Refs #7964 — no-PR merge writes result with dash pr and base SHA."""
    from issuesmith.verbs.finalize import read_result

    host, client, env, target_slug, origin, *_rest = no_pr_target_env
    number = client.issue_create("no pr result", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    main_after = _git(origin, "rev-parse", "main").stdout.strip()
    parsed = read_result(client, number)
    assert parsed is not None
    assert parsed["pr"] == "-"
    assert parsed["merge_commit"] == main_after


def test_merge_step_result_version_from_bump_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — version line reflects publish bump commit or dash."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import read_result

    def _run_merge_with_bump(worktree: Path, forge: LocalForge, number: int) -> dict[str, str] | None:
        _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
        monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
        monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
        monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
        monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "-")
        monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "-")
        ctx = _merge_step_ctx(worktree, str(number))
        assert develop_merge.run(ctx, StepConfig()).status == "done"
        return read_result(forge, number)

    def _init_worktree_with_origin(parent: Path) -> Path:
        parent.mkdir(parents=True, exist_ok=True)
        bare = parent / "origin.git"
        worktree = parent / "wt"
        worktree.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "T"], check=True)
        (worktree / "f.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "f.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(["git", "-C", str(worktree), "push", "-u", "origin", "main"], check=True, capture_output=True)
        return worktree

    forge = LocalForge(tmp_path / "forge-bump")
    bump_issue = forge.issue_create("bump", "b")
    bump_wt = _init_worktree_with_origin(tmp_path / "bump")
    bump_version = "9.9.9"
    subprocess.run(
        [
            "git",
            "-C",
            str(bump_wt),
            "commit",
            "--allow-empty",
            "-m",
            f"{BUMP_SUBJECT_PREFIX}{bump_version}",
        ],
        check=True,
        capture_output=True,
    )
    with_bump = _run_merge_with_bump(bump_wt, forge, bump_issue)
    assert with_bump is not None
    assert with_bump["version"] == bump_version

    forge_plain = LocalForge(tmp_path / "forge-plain")
    plain_issue = forge_plain.issue_create("plain", "b")
    plain_wt = _init_worktree_with_origin(tmp_path / "plain")
    without_bump = _run_merge_with_bump(plain_wt, forge_plain, plain_issue)
    assert without_bump is not None
    assert without_bump["version"] == "-"
