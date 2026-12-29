"""Tests for the bump decision (B1-B4), ``run_bump`` and ``main``."""

import os
import subprocess
from pathlib import Path

import pytest

from issuesmith.ops.version_bump import decide_bump, main, run_bump

PYPROJECT = """\
[project]
name = "demo"
version = "3.14.7"

[project.scripts]
alpha = "demo.cli:alpha"
beta = "demo.cli:beta"
"""

MOD_BASE = '__all__ = ["one", "two"]\n\n\ndef one(a, b):\n    return a\n\n\ndef two():\n    return 2\n'


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo: Path, message: str, files: dict[str, str] | None = None) -> None:
    for rel, text in (files or {}).items():
        write(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


def make_repo(tmp_path: Path, files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    base_files = {"pyproject.toml": PYPROJECT, "src/pkg/mod.py": MOD_BASE}
    base_files.update(files or {})
    commit(repo, "chore: initial", base_files)
    return repo, git(repo, "rev-parse", "HEAD")


# --- B1 ---------------------------------------------------------------------


def test_breaking_subject_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "feat!: drop old api")
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B1")


def test_breaking_scoped_subject_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "refactor(core)!: rename things")
    assert decide_bump(repo, base).reason_code == "B1"


def test_breaking_footer_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "feat: new thing\n\nBody text.\n\nBREAKING CHANGE: old flag removed")
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B1")


def test_breaking_hyphen_footer_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "fix: tweak\n\nBREAKING-CHANGE: behaviour differs")
    assert decide_bump(repo, base).reason_code == "B1"


def test_bump_commit_subject_is_skipped(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "chore: bump version to 3.15.0!: x")
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Z", "Z")


def test_plain_commit_is_patch(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "fix: small thing")
    assert decide_bump(repo, base).bump_type == "Z"


# --- B2 ---------------------------------------------------------------------


def test_removed_export_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "refactor: trim", {"src/pkg/mod.py": MOD_BASE.replace('"one", "two"', '"one"')})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B2")


def test_deleted_module_with_exports_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    (repo / "src/pkg/mod.py").unlink()
    commit(repo, "refactor: remove module")
    assert decide_bump(repo, base).reason_code == "B2"


def test_added_export_is_not_b2(tmp_path):
    repo, base = make_repo(tmp_path)
    new = MOD_BASE.replace('"one", "two"', '"one", "two", "three"') + "\n\ndef three():\n    return 3\n"
    commit(repo, "refactor: grow", {"src/pkg/mod.py": new})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Z", "Z")


# --- B3 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "new_sig",
    [
        "a, b, c",  # new required positional
        "a",  # positional removed
        "b, a",  # reordered
        "a, b, *, k",  # new required keyword-only
    ],
)
def test_incompatible_signature_is_minor(tmp_path, new_sig):
    repo, base = make_repo(tmp_path)
    new = MOD_BASE.replace("def one(a, b):", f"def one({new_sig}):")
    commit(repo, "refactor: sig", {"src/pkg/mod.py": new})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B3")


def test_default_removed_is_minor(tmp_path):
    repo, base = make_repo(tmp_path, {"src/pkg/mod.py": MOD_BASE.replace("(a, b)", "(a, b=1)")})
    new = MOD_BASE
    commit(repo, "refactor: sig", {"src/pkg/mod.py": new})
    # base already has "b=1" because base commit included the override
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B3")


def test_varargs_removed_is_minor(tmp_path):
    repo, base = make_repo(
        tmp_path, {"src/pkg/mod.py": MOD_BASE.replace("(a, b)", "(a, *args, **kw)")}
    )
    commit(repo, "refactor: sig", {"src/pkg/mod.py": MOD_BASE.replace("(a, b)", "(a)")})
    assert decide_bump(repo, base).reason_code == "B3"


def test_trailing_argument_with_default_is_patch(tmp_path):
    repo, base = make_repo(tmp_path)
    new = MOD_BASE.replace("def one(a, b):", "def one(a, b, c=3, *, k=1):")
    commit(repo, "feat: optional arg", {"src/pkg/mod.py": new})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Z", "Z")


def test_signature_change_outside_all_is_patch(tmp_path):
    repo, base = make_repo(tmp_path)
    new = MOD_BASE + "\n\ndef private(x):\n    return x\n"
    commit(repo, "feat: private", {"src/pkg/mod.py": new})
    base2 = git(repo, "rev-parse", "HEAD")
    commit(repo, "refactor: private", {"src/pkg/mod.py": new.replace("(x)", "(x, y)")})
    assert decide_bump(repo, base2).bump_type == "Z"


# --- B4 ---------------------------------------------------------------------


def test_removed_script_key_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "refactor: drop", {"pyproject.toml": PYPROJECT.replace('beta = "demo.cli:beta"\n', "")})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B4")


def test_changed_script_value_is_minor(tmp_path):
    repo, base = make_repo(tmp_path)
    new = PYPROJECT.replace("demo.cli:beta", "demo.other:beta")
    commit(repo, "refactor: retarget", {"pyproject.toml": new})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Y", "B4")


def test_removed_entry_point_group_key_is_minor(tmp_path):
    ep = PYPROJECT + '\n[project.entry-points."demo.plugins"]\nfoo = "demo.plug:foo"\nbar = "demo.plug:bar"\n'
    repo, base = make_repo(tmp_path, {"pyproject.toml": ep})
    commit(repo, "refactor: drop", {"pyproject.toml": ep.replace('bar = "demo.plug:bar"\n', "")})
    assert decide_bump(repo, base).reason_code == "B4"


def test_added_script_key_is_patch(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "feat: gamma", {"pyproject.toml": PYPROJECT + 'gamma = "demo.cli:gamma"\n'})
    d = decide_bump(repo, base)
    assert (d.bump_type, d.reason_code) == ("Z", "Z")


def test_removed_key_in_other_table_is_patch(tmp_path):
    text = PYPROJECT + '\n[tool.demo]\nopt = "x"\nother = "y"\n'
    repo, base = make_repo(tmp_path, {"pyproject.toml": text})
    commit(repo, "chore: cfg", {"pyproject.toml": text.replace('other = "y"\n', "")})
    assert decide_bump(repo, base).bump_type == "Z"


# --- diff unavailable -------------------------------------------------------


def test_unknown_base_is_patch(tmp_path):
    repo, _ = make_repo(tmp_path)
    d = decide_bump(repo, "no-such-rev")
    assert (d.bump_type, d.reason_code) == ("Z", "Z")


def test_non_git_directory_is_patch(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert decide_bump(plain, "HEAD").bump_type == "Z"


# --- run_bump / main --------------------------------------------------------


def test_run_bump_minor_commit(tmp_path, capsys):
    repo, base = make_repo(tmp_path)
    commit(repo, "feat!: break it")
    assert run_bump(repo, base) == 0
    out = capsys.readouterr().out
    assert "VERSION_BUMP_TYPE: Y" in out
    assert 'version = "3.15.0"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
    assert git(repo, "log", "-1", "--format=%s").startswith("chore: bump version to 3.15.0")
    assert git(repo, "status", "--porcelain") == ""


def test_run_bump_patch(tmp_path, capsys):
    repo, base = make_repo(tmp_path)
    commit(repo, "fix: tiny")
    assert run_bump(repo, base) == 0
    assert "VERSION_BUMP_TYPE: Z" in capsys.readouterr().out
    assert 'version = "3.14.8"' in (repo / "pyproject.toml").read_text(encoding="utf-8")


def test_run_bump_without_pyproject_fails(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    commit(repo, "chore: initial", {"README.txt": "hi\n"})
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, "feat!: x")
    head = git(repo, "rev-parse", "HEAD")
    assert run_bump(repo, base) == 1
    assert git(repo, "rev-parse", "HEAD") == head
    captured = capsys.readouterr()
    assert "VERSION_BUMP_TYPE" not in captured.out
    assert "error[NOT_FOUND]" in captured.err
    assert "pyproject.toml" in captured.err


def test_run_bump_missing_worktree_fails(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert run_bump(missing, "HEAD") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    errors = [ln for ln in captured.err.splitlines() if ln.startswith("error[")]
    assert len(errors) == 1
    assert errors[0].startswith("error[NOT_FOUND]:")
    assert str(missing) in errors[0]


def test_main_missing_worktree_fails(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert main(["--worktree", str(missing), "--base", "HEAD"]) == 1
    assert capsys.readouterr().out == ""


def test_run_bump_without_version_line(tmp_path, capsys):
    text = '[project]\nname = "demo"\n'
    repo, base = make_repo(tmp_path, {"pyproject.toml": text})
    commit(repo, "feat!: x")
    head = git(repo, "rev-parse", "HEAD")
    assert run_bump(repo, base) == 0
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == text
    assert git(repo, "rev-parse", "HEAD") == head
    assert "version field not found" in capsys.readouterr().err


def test_run_bump_commit_failure_returns_one(tmp_path, capsys):
    repo, base = make_repo(tmp_path)
    commit(repo, "fix: x")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    assert run_bump(repo, base) == 1


def test_main_runs_bump(tmp_path):
    repo, base = make_repo(tmp_path)
    commit(repo, "fix: x")
    assert main(["--worktree", str(repo), "--base", base]) == 0
    assert 'version = "3.14.8"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
