"""Design fingerprint normalization and the record ``prepare.run`` keeps per worktree."""
import os
import subprocess
from pathlib import Path

import pytest

BRANCH = "feat/design-snapshot"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def cfg(monkeypatch, pytestconfig):
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(bundled))
    from issuesmith.config import get_config, reset_config_cache

    reset_config_cache()
    yield get_config()
    reset_config_cache()


def _body(cfg, design: str, ac: str = "- [ ] tests pass") -> str:
    s = cfg.sections
    return f"## {s['background']}\n\nwhy\n\n## {s['design']}\n\n{design}\n\n## {s['acceptance_criteria']}\n\n{ac}\n"


class _Forge:
    def __init__(self, body: str) -> None:
        self.body = body

    def issue_get(self, number, fields=None):
        return {"number": number, "labels": [], "body": self.body}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    work = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "README").write_text("x\n")
    _git(work, "add", "README")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "push", "-q", "-u", "origin", "main")
    monkeypatch.chdir(work)
    return work


def _run_prepare(cfg, monkeypatch, worktree: Path, body: str, **ctx_fields):
    from issuesmith.contract import StepContext
    from issuesmith.lines.develop import prepare

    monkeypatch.setattr(prepare, "get_forge", lambda *a, **k: _Forge(body))
    fields = dict(
        issue_number="7",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="test",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch=BRANCH,
    )
    fields.update(ctx_fields)
    return prepare.run(StepContext(**fields), cfg.steps["prepare"])


def _has_branch(repo: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"], check=False
    )
    return proc.returncode == 0


def test_moving_a_line_between_design_and_ac_changes_fingerprint(cfg):
    from issuesmith.design_snapshot import fingerprint

    before = _body(cfg, "- keep\n- moved", "- [ ] tests pass")
    after = _body(cfg, "- keep", "- moved\n- [ ] tests pass")
    assert fingerprint(before) != fingerprint(after)


def test_prepare_keeps_record_of_existing_worktree_after_design_edit(cfg, repo, tmp_path, monkeypatch):
    from issuesmith.design_snapshot import snapshot_path

    worktree = tmp_path / "wt"
    assert _run_prepare(cfg, monkeypatch, worktree, _body(cfg, "- old")).status == "done"
    record = snapshot_path(worktree)
    before = record.read_bytes()
    assert _run_prepare(cfg, monkeypatch, worktree, _body(cfg, "- new")).status == "done"
    assert record.read_bytes() == before


@pytest.mark.parametrize("branch_existed", [False, True])
def test_failed_record_removes_created_worktree_and_new_branch(cfg, repo, tmp_path, monkeypatch, branch_existed):
    if branch_existed:
        _git(repo, "branch", BRANCH, "main")

    attempted = []

    def _fail(src, dst, *_a, **_k):
        attempted.append((Path(src), Path(dst)))
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _fail)
    worktree = tmp_path / "wt"
    result = _run_prepare(cfg, monkeypatch, worktree, _body(cfg, "- d"))
    assert result.status == "andon"
    assert result.andon.rule_id == "prepare.design_snapshot_failed"
    assert "disk full" in result.andon.summary
    assert "cleanup failed" not in result.andon.summary
    assert not worktree.exists()
    assert _has_branch(repo) is branch_existed
    assert attempted
    for tmp, final in attempted:
        assert not final.exists()
        assert not tmp.exists()


def test_failed_cleanup_command_is_named_in_summary(cfg, repo, tmp_path, monkeypatch):
    from issuesmith.design_snapshot import snapshot_path

    worktree = tmp_path / "wt"
    real_replace = os.replace

    def _lock_then_fail(src, dst):
        real_replace(src, dst)
        _git(worktree, "worktree", "lock", str(worktree))
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _lock_then_fail)
    result = _run_prepare(cfg, monkeypatch, worktree, _body(cfg, "- d"))
    assert result.andon.rule_id == "prepare.design_snapshot_failed"
    assert "cleanup failed: git -C" in result.andon.summary
    assert "worktree remove --force" in result.andon.summary
    assert not list(snapshot_path(worktree).parent.glob("*.tmp"))


@pytest.mark.parametrize(
    "ctx_fields",
    [
        {"is_cross_repo": "true", "target_clone_path": "", "target_repo": ""},
        {"is_cross_repo": "false"},
    ],
    ids=["target_clone", "repo_root"],
)
def test_unresolvable_repository_is_a_worktree_failure(cfg, tmp_path, monkeypatch, ctx_fields):
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    result = _run_prepare(cfg, monkeypatch, tmp_path / "wt", "", **ctx_fields)
    assert result.status == "andon"
    assert result.andon.rule_id == "prepare.worktree_failed"


def test_star_checkbox_tick_keeps_fingerprint(cfg):
    from issuesmith.design_snapshot import fingerprint

    assert fingerprint(_body(cfg, "d", "* [ ] a")) == fingerprint(_body(cfg, "d", "* [x] a"))
    assert fingerprint(_body(cfg, "d", "- [ ] a")) == fingerprint(_body(cfg, "d", "- [X] a"))
