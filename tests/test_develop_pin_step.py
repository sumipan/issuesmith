"""Outcomes of ``issuesmith.lines.develop.pin.run``.

Covered: the newest stable upstream tag wins, only the package's dependency
line changes and is committed, an up-to-date pin changes nothing, a missing or
duplicated requirement stops with an andon, the language pack of ``issuesmith``
gains missing keys while keeping existing text, and failures reset the worktree.

Only process boundaries are used: the local forge and real ``git`` processes,
all under ``tmp_path``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.config import StepConfig, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import pin

OLD = "v1.0.0"
NEWEST = "v1.10.0"  # sorts below v1.2.0 as text, above it as a version
TAGS = [OLD, "v1.2.0", NEWEST, "v2.0.0rc1", "release-3"]
OTHER = "other-lib"
OTHER_LINE = "other-lib @ git+file:///nonexistent/other.git@v0.1.0"
LANGUAGE_PY = (
    "from dataclasses import dataclass\n\n\n"
    "@dataclass\nclass LanguagePack:\n    greeting: str\n    farewell: str\n\n\n"
    'EN = LanguagePack(greeting="Hello", farewell="Goodbye")\n'
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _make_upstream(root: Path, files: dict[str, str] | None = None) -> Path:
    """Bare ``up.git`` with every tag in ``TAGS`` pointing at the same tree."""
    bare = root / "up.git"
    scratch = root / "up-scratch"
    scratch.mkdir()
    _git(root, "init", "-q", "--bare", str(bare))
    _git(scratch, "init", "-q", "-b", "main")
    _git(scratch, "config", "user.email", "t@example.invalid")
    _git(scratch, "config", "user.name", "t")
    (scratch / "README").write_text("upstream\n")
    for rel, content in (files or {}).items():
        (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
        (scratch / rel).write_text(content)
    _git(scratch, "add", "-A")
    _git(scratch, "commit", "-q", "-m", "release")
    for tag in TAGS:
        _git(scratch, "tag", tag)
    _git(scratch, "remote", "add", "origin", str(bare))
    _git(scratch, "push", "-q", "origin", "main", "--tags")
    return bare


def _pyproject(deps: list[str]) -> str:
    items = "".join(f'    "{d}",\n' for d in deps)
    return (
        '[project]\nname = "host"\nversion = "0"\n'
        f"dependencies = [\n{items}]\n\n[tool.x]\nkeep = true\n"
    )


def _make_worktree(root: Path, deps: list[str], extra: dict[str, str] | None = None) -> Path:
    origin = root / "origin.git"
    work = root / "w"
    work.mkdir()
    _git(root, "init", "-q", "--bare", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / "pyproject.toml").write_text(_pyproject(deps))
    for rel, content in (extra or {}).items():
        (work / rel).write_text(content)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    return work


def _run(work: Path, package: str, title: str | None = None):
    title = title if title is not None else f"deps: bump {package} to {NEWEST}"
    number = get_forge().issue_create(title, "body")
    ctx = StepContext(
        issue_number=str(number),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path="",
        source="t",
        workflow_name="w",
        worktree_path=str(work),
        issue_repo="owner/name",
    )
    return pin.run(ctx, StepConfig())


def _dep(bare: Path, tag: str, package: str = "libx") -> str:
    return f"{package} @ git+file://{bare}@{tag}"


def _setup(env: Path, tag: str = OLD, package: str = "libx") -> tuple[Path, Path]:
    bare = _make_upstream(env)
    work = _make_worktree(env, [OTHER_LINE, _dep(bare, tag, package)])
    return work, bare


def test_newest_stable_tag_is_committed_and_only_that_line_changes(env):
    work, bare = _setup(env)
    before = (work / "pyproject.toml").read_text().splitlines()
    head = _git(work, "rev-parse", "HEAD")

    result = _run(work, "libx")

    assert result.status == "done"
    assert "PIN_DONE" in result.markers
    after = (work / "pyproject.toml").read_text().splitlines()
    assert len(after) == len(before)
    changed = [(b, a) for b, a in zip(before, after) if b != a]
    assert changed == [(f'    "{_dep(bare, OLD)}",', f'    "{_dep(bare, NEWEST)}",')]
    assert _git(work, "rev-parse", "HEAD~1") == head
    assert _git(work, "diff", "--name-only", "HEAD~1", "HEAD") == "pyproject.toml"
    assert _git(work, "log", "-1", "--format=%s") == f"chore: bump libx to {NEWEST}"
    assert _git(work, "status", "--porcelain") == ""


def test_package_name_is_matched_after_normalisation(env):
    bare = _make_upstream(env)
    work = _make_worktree(env, [OTHER_LINE, _dep(bare, OLD, "Lib_X")])

    result = _run(work, "lib-x")

    assert "PIN_DONE" in result.markers
    assert f"@{NEWEST}" in (work / "pyproject.toml").read_text()


def test_pin_already_newest_changes_nothing(env):
    work, _ = _setup(env, tag=NEWEST)
    head = _git(work, "rev-parse", "HEAD")
    raw = (work / "pyproject.toml").read_bytes()

    result = _run(work, "libx")

    assert result.status == "done"
    assert "PIN_CURRENT" in result.markers
    assert _git(work, "rev-parse", "HEAD") == head
    assert (work / "pyproject.toml").read_bytes() == raw


@pytest.mark.parametrize("duplicate", [True, False], ids=["two-lines", "no-line"])
def test_unsupported_requirement_stops_with_andon(env, duplicate):
    bare = _make_upstream(env)
    deps = [OTHER_LINE]
    if duplicate:
        deps += [_dep(bare, OLD), _dep(bare, "v1.1.0")]
    work = _make_worktree(env, deps)
    head = _git(work, "rev-parse", "HEAD")

    result = _run(work, "libx")

    assert result.status == "andon"
    assert result.andon.rule_id == "pin.unsupported_requirement"
    assert "libx" in result.andon.summary
    assert _git(work, "rev-parse", "HEAD") == head


def test_non_git_requirement_is_unsupported(env):
    work = _make_worktree(env, ["libx>=1.0"])

    result = _run(work, "libx")

    assert result.andon.rule_id == "pin.unsupported_requirement"


def test_language_pack_gains_missing_keys_and_keeps_existing_text(env):
    bare = _make_upstream(env, {"src/issuesmith/language.py": LANGUAGE_PY})
    work = _make_worktree(
        env,
        [_dep(bare, OLD, "issuesmith")],
        {
            "issuesmith.yaml": "language_pack: lang.yaml\n",
            "lang.yaml": "greeting: Custom hello\n",
        },
    )

    result = _run(work, "issuesmith")

    assert "PIN_DONE" in result.markers
    pack = yaml.safe_load((work / "lang.yaml").read_text())
    assert pack == {"greeting": "Custom hello", "farewell": "Goodbye"}
    committed = _git(work, "diff", "--name-only", "HEAD~1", "HEAD").splitlines()
    assert sorted(committed) == ["lang.yaml", "pyproject.toml"]
    assert _git(work, "status", "--porcelain") == ""


def test_language_source_failure_resets_worktree(env):
    bare = _make_upstream(env)  # tagged tree has no language.py
    work = _make_worktree(
        env,
        [_dep(bare, OLD, "issuesmith")],
        {"issuesmith.yaml": "language_pack: lang.yaml\n", "lang.yaml": "greeting: x\n"},
    )
    raw = (work / "pyproject.toml").read_bytes()
    head = _git(work, "rev-parse", "HEAD")

    result = _run(work, "issuesmith")

    assert result.andon.rule_id == "pin.language_source_failed"
    assert (work / "pyproject.toml").read_bytes() == raw
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(work, "status", "--porcelain") == ""


@pytest.mark.parametrize("pack", ["../outside.yaml", "/abs/lang.yaml"])
def test_language_pack_outside_worktree_is_rejected(env, pack):
    bare = _make_upstream(env, {"src/issuesmith/language.py": LANGUAGE_PY})
    work = _make_worktree(
        env,
        [_dep(bare, OLD, "issuesmith")],
        {"issuesmith.yaml": f"language_pack: {pack}\n"},
    )
    raw = (work / "pyproject.toml").read_bytes()

    result = _run(work, "issuesmith")

    assert result.andon.rule_id == "pin.language_pack_invalid"
    assert (work / "pyproject.toml").read_bytes() == raw
    assert not (env / "outside.yaml").exists()


def test_unreadable_upstream_tags_reset_worktree(env):
    missing = env / "missing.git"
    work = _make_worktree(env, [_dep(missing, OLD)])
    raw = (work / "pyproject.toml").read_bytes()
    (work / "pyproject.toml").write_text("dirty\n")  # tracked edit must be reset

    result = _run(work, "libx")

    assert result.status == "andon"
    assert result.andon.rule_id == "pin.tags_fetch_failed"
    assert _git(work, "rev-parse", "HEAD") == _git(work, "rev-parse", "origin/main")
    assert _git(work, "status", "--porcelain") == ""
    assert (work / "pyproject.toml").read_bytes() == raw


def test_upstream_without_stable_tags_is_an_andon(env):
    bare = env / "up.git"
    scratch = env / "s"
    scratch.mkdir()
    _git(env, "init", "-q", "--bare", str(bare))
    _git(scratch, "init", "-q", "-b", "main")
    _git(scratch, "config", "user.email", "t@example.invalid")
    _git(scratch, "config", "user.name", "t")
    (scratch / "f").write_text("x")
    _git(scratch, "add", "-A")
    _git(scratch, "commit", "-q", "-m", "c")
    _git(scratch, "tag", "v2.0.0rc1")
    _git(scratch, "remote", "add", "origin", str(bare))
    _git(scratch, "push", "-q", "origin", "main", "--tags")
    work = _make_worktree(env, [_dep(bare, OLD)])

    result = _run(work, "libx")

    assert result.andon.rule_id == "pin.tags_fetch_failed"


def test_title_without_bump_pattern_is_an_andon(env):
    work, _ = _setup(env)
    raw = (work / "pyproject.toml").read_bytes()

    result = _run(work, "libx", title="update things")

    assert result.andon.rule_id == "pin.title_format"
    assert (work / "pyproject.toml").read_bytes() == raw


def test_invalid_pyproject_is_an_andon(env):
    work = _make_worktree(env, [])
    (work / "pyproject.toml").write_text("not = [valid\n")
    _git(work, "commit", "-q", "-am", "break")
    _git(work, "push", "-q", "origin", "main")

    result = _run(work, "libx")

    assert result.andon.rule_id == "pin.invalid_pyproject"
