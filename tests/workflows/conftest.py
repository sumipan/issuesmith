"""Pytest fixtures for develop workflow E2E tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.config import reset_config_cache
from issuesmith.lines import extract_line
from tests.workflows._develop_host import (
    _FAKE_AGENT,
    _REPO_ROOT,
    _git,
    _init_feature_seed,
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
