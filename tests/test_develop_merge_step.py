"""Tests for the no-PR merge path and the early exits of ``lines.develop.merge.run``.

Everything runs against a real local ``LocalForge`` and real git repositories
under ``tmp_path``. Polling intervals are set to 0 through the module constants.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith import config as config_mod
from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import merge
from issuesmith.verbs.finalize import read_result, write_result

REPO = "example/reference-host"
BRANCH = "feat/issue-1-abc"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _identity(repo: Path) -> None:
    git(repo, "config", "user.name", "tester")
    git(repo, "config", "user.email", "tester@example.invalid")


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


class Setup:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_config: Path, use_local_forge
    ):
        self.origin = tmp_path / "origin.git"
        self.forge_root = tmp_path / "forge"
        self.forge_root.mkdir()
        self.worktree = tmp_path / "work"
        self.other = tmp_path / "other"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(self.origin)],
            check=True, capture_output=True,
        )
        git(tmp_path, "clone", str(self.origin), str(self.other))
        _identity(self.other)
        git(self.other, "checkout", "-b", "main")
        commit_file(self.other, "base.txt", "base\n")
        git(self.other, "push", "origin", "main")
        git(tmp_path, "clone", str(self.origin), str(self.worktree))
        _identity(self.worktree)
        git(self.worktree, "checkout", "-b", BRANCH)
        self.feature_sha = commit_file(self.worktree, "feature.txt", "feature\n")
        tmp_config.write_text(
            tmp_config.read_text() + f"\ntarget_remotes:\n  {REPO}: {self.origin}\n"
        )
        config_mod.reset_config_cache()
        use_local_forge(self.forge_root)
        for name in ("GHDAG_REDO_ATTEMPT", "GHDAG_REDO_REASON_PATH", "GHDAG_REDO_PREVIOUS_RESULT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(merge, "_CHECK_WAIT_SECONDS", 0)
        monkeypatch.setattr(merge, "_STATE_WAIT_SECONDS", 0)
        self.forge = LocalForge(self.forge_root)
        self.issue = self.forge.issue_create("t", "b")

    def ctx(self, worktree: Path | None = None) -> StepContext:
        return StepContext(
            issue_number=str(self.issue),
            base_branch="main",
            handler_name="develop",
            is_cross_repo="false",
            target_clone_path="",
            source="",
            workflow_name="develop",
            worktree_path=str(worktree or self.worktree),
            branch=BRANCH,
            target_repo=REPO,
            issue_repo=REPO,
        )

    def run(self, ctx: StepContext | None = None):
        return merge.run(ctx or self.ctx(), StepConfig(module="issuesmith.lines.develop.merge"))

    def origin_main(self) -> str:
        return git(self.origin, "rev-parse", "main")

    def is_on_origin_main(self, sha: str) -> bool:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, "main"],
            cwd=self.origin, capture_output=True,
        )
        return proc.returncode == 0

    def issue_state(self) -> str:
        return str(self.forge.issue_get(self.issue)["state"]).lower()


@pytest.fixture
def setup(tmp_path, monkeypatch, tmp_config, use_local_forge):
    return Setup(tmp_path, monkeypatch, tmp_config, use_local_forge)


def test_no_pr_rebases_and_fast_forwards_base(setup):
    # base moved ahead, so a rebase is needed before the fast-forward push
    moved = commit_file(setup.other, "moved.txt", "moved\n")
    git(setup.other, "push", "origin", "main")

    result = setup.run()

    assert result.status == "done"
    assert "MERGE_DONE" in result.markers
    tip = setup.origin_main()
    assert tip != moved
    assert git(setup.origin, "rev-parse", f"{tip}^") == moved
    assert git(setup.origin, "show", f"{tip}:feature.txt") == "feature"
    assert setup.issue_state() == "closed"


def test_no_pr_records_merge_commit_on_origin_main(setup):
    result = setup.run()

    assert result.status == "done"
    recorded = read_result(setup.forge, setup.issue)
    assert recorded["merge_commit"] == setup.origin_main()
    assert recorded["pr"] == "-"
    assert setup.is_on_origin_main(recorded["merge_commit"])


def test_no_pr_rebase_conflict_raises_andon(setup):
    commit_file(setup.other, "feature.txt", "other\n")
    git(setup.other, "push", "origin", "main")
    before = setup.origin_main()

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.rebase_conflict"
    assert "feature.txt" in result.andon.summary
    assert setup.origin_main() == before


def test_not_ahead_of_base_finishes_without_merging(setup):
    git(setup.worktree, "reset", "--hard", "origin/main")
    before = setup.origin_main()

    result = setup.run()

    assert result.status == "done"
    assert setup.origin_main() == before
    recorded = read_result(setup.forge, setup.issue)
    assert recorded["merge_commit"] == "-"
    assert recorded["pr"] == "-"
    assert setup.issue_state() == "closed"


def test_missing_worktree_without_earlier_result_raises_andon(setup, tmp_path):
    result = setup.run(setup.ctx(tmp_path / "gone"))

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.worktree_missing"
    assert setup.issue_state() == "open"


def test_missing_worktree_with_all_dash_result_finishes(setup, tmp_path):
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="-", merge_commit="-", version="-")

    result = setup.run(setup.ctx(tmp_path / "gone"))

    assert result.status == "done"
    assert setup.issue_state() == "closed"


def test_missing_worktree_with_merge_commit_on_base_finishes(setup, tmp_path, monkeypatch):
    sha = setup.origin_main()
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="-", merge_commit=sha, version="-")
    # the config root (tmp_path) is the host checkout the commit is looked up in
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "remote", "add", "origin", str(setup.origin))

    result = setup.run(setup.ctx(tmp_path / "gone"))

    assert result.status == "done"
    assert setup.issue_state() == "closed"


def test_missing_worktree_with_merge_commit_not_on_base_raises_andon(setup, tmp_path, monkeypatch):
    stray = setup.feature_sha  # exists only on the feature branch, not on origin
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="-", merge_commit=stray, version="-")
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "remote", "add", "origin", str(setup.origin))

    result = setup.run(setup.ctx(tmp_path / "gone"))

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.worktree_missing"


def test_gate_autofixes_are_committed_before_merge(setup):
    (setup.worktree / "base.txt").write_text("fixed\n")

    result = setup.run()

    assert result.status == "done"
    assert git(setup.origin, "show", "main:base.txt") == "fixed"


def test_conflict_reject_prepares_redo_and_replies(setup, capsys):
    commit_file(setup.other, "feature.txt", "other\n")
    git(setup.other, "push", "origin", "main")
    step = StepConfig(module="issuesmith.lines.develop.merge", conflict="reject")

    result = merge.run(setup.ctx(), step)

    assert result.status == "done"
    assert result.markers == []
    out = capsys.readouterr().out
    assert "rejected" in out
    # the worktree was reset to the moved base for the redo
    assert git(setup.worktree, "rev-parse", "HEAD") == setup.origin_main()


def test_check_classification_helpers():
    checks = [
        {"name": "a", "status": "completed", "conclusion": "success"},
        {"name": "b", "status": "in_progress"},
        {"name": "c", "status": "completed", "conclusion": "failure",
         "html_url": "https://x/actions/runs/42/job/1"},
        {"name": "d", "status": "completed", "conclusion": None},
    ]
    pending, failed = merge._classify_checks(checks)
    assert pending == ["b"]
    assert failed == ["c (https://x/actions/runs/42/job/1)", "d"]
    display, names, run_ids = merge._failed_check_rerun_info(checks)
    assert names == ["c", "d"]
    assert run_ids == [42, None]
    assert display == failed
    assert merge._ci_rerun_done([42], {42: {"run_attempt": 2}})
    assert not merge._ci_rerun_done([42], {42: {"run_attempt": 1}})
    assert not merge._ci_rerun_done([None], {})


def test_url_and_push_helpers():
    assert merge._pr_number_from_url("https://h/o/r/pull/7\n") == 7
    assert merge._pr_number_from_url("nothing") is None
    assert merge._push_rejected("! [rejected] x (fetch first)")
    assert not merge._push_rejected("permission denied")
    assert merge._run_id_from_html_url("https://h/actions/runs/9/job/2") == 9


class _Checks:
    def __init__(self, *rounds, error=None, closed=None, history_checks=None, pr_list_error=None):
        self.rounds = list(rounds)
        self.error = error
        self.closed = closed or []
        self.history_checks = history_checks or {}
        self.pr_list_error = pr_list_error
        self.polled = 0

    def pr_list(self, *, state=None, repo=None, limit=None, **_):
        if self.pr_list_error:
            raise self.pr_list_error
        return self.closed

    def pr_checks(self, number, repo=None):
        if number in self.history_checks:
            return self.history_checks[number]
        self.polled += 1
        if self.error:
            raise self.error
        return self.rounds.pop(0) if len(self.rounds) > 1 else self.rounds[0]


def test_wait_pr_checks_polls_pending_until_passing(monkeypatch, tmp_path):
    pending = [{"name": "ci", "status": "queued"}]
    ok = [{"name": "ci", "status": "completed", "conclusion": "success"}]
    sleeps = []
    monkeypatch.setattr(merge, "_sleep", sleeps.append)
    res, left, rerun = merge._wait_pr_checks(_Checks(pending, ok), REPO, 1, 5, worktree=tmp_path)
    assert res is None and rerun == [] and left == 3
    assert len(sleeps) == 1


def test_wait_pr_checks_times_out_when_still_pending(monkeypatch, tmp_path):
    pending = [{"name": "ci", "status": "queued"}]
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    res, _, _ = merge._wait_pr_checks(_Checks(pending), REPO, 1, 2, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_timeout"
    assert "ci" in res.andon.summary


def test_wait_pr_checks_reports_check_errors(tmp_path):
    res, _, _ = merge._wait_pr_checks(_Checks([], error=RuntimeError("boom")), REPO, 1, 2, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_error"
    assert "boom" in res.andon.summary


def test_wait_pr_checks_accepts_no_checks_after_grace(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    client = _Checks([])
    res, _, _ = merge._wait_pr_checks(client, REPO, 1, 10, worktree=tmp_path)
    assert res is None
    assert client.polled == merge._CHECK_GRACE_ATTEMPTS


_PASSING = [{"name": "ci", "status": "completed", "conclusion": "success"}]


def test_wait_pr_checks_andons_when_expected_checks_never_register(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    client = _Checks([], closed=[{"number": 7}], history_checks={7: _PASSING})
    res, _, _ = merge._wait_pr_checks(client, REPO, 1, 10, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_timeout"
    for text in ("PR #1", "no check was registered", "#7", "path filters"):
        assert text in res.andon.summary


def test_wait_pr_checks_waits_for_checks_after_grace_when_expected(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    client = _Checks([], [], [], [], _PASSING, closed=[{"number": 7}], history_checks={7: _PASSING})
    res, _, _ = merge._wait_pr_checks(client, REPO, 1, 10, worktree=tmp_path)
    assert res is None
    failing = [{"name": "ci", "status": "completed", "conclusion": "failure"}]
    client = _Checks([], [], [], [], failing, closed=[{"number": 7}], history_checks={7: _PASSING})
    res, _, _ = merge._wait_pr_checks(client, REPO, 1, 10, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_failed"


def test_wait_pr_checks_uses_workflow_file_when_no_history(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text("on:\n  pull_request: {}\njobs: {}\n")
    res, _, _ = merge._wait_pr_checks(_Checks([]), REPO, 1, 10, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_timeout"
    assert ".github/workflows/ci.yml" in res.andon.summary
    (wf / "ci.yml").write_text("on: push\njobs: {}\n")
    res, _, _ = merge._wait_pr_checks(_Checks([]), REPO, 1, 10, worktree=tmp_path)
    assert res is None


def test_wait_pr_checks_andons_when_expectation_unreadable(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    client = _Checks([], pr_list_error=RuntimeError("no list"))
    res, _, _ = merge._wait_pr_checks(client, REPO, 1, 10, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_error"
    assert "no list" in res.andon.summary
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "bad.yml").write_text("on: [unclosed\n")
    res, _, _ = merge._wait_pr_checks(_Checks([]), REPO, 1, 10, worktree=tmp_path)
    assert res.andon.rule_id == "merge.pr_checks_error"


def test_merge_via_pr_does_not_merge_when_expected_checks_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "_sleep", lambda s: None)
    monkeypatch.setattr(merge, "_wait_merge_state", lambda *a, **k: {"mergeable": "MERGEABLE"})
    merged = []
    monkeypatch.setattr(merge, "merge_pr", lambda *a, **k: merged.append(1))
    client = _Checks([], closed=[{"number": 7}], history_checks={7: _PASSING})
    res = merge._merge_via_pr(tmp_path, client, REPO, 1, "feat/x", "main")
    assert res.andon.rule_id == "merge.pr_checks_timeout"
    assert merged == []


def _host_with_worktrees(
    tmp_path: Path, tmp_config: Path, use_local_forge, rel_dir: str
):
    host = tmp_path / "host"
    host.mkdir()
    git(host, "init", "-b", "main")
    _identity(host)
    commit_file(host, "base.txt", "base\n")
    wt_dir = host / rel_dir
    git(host, "worktree", "add", str(wt_dir / "issue-7-aaaa"), "-b", "feat/issue-7-aaaa")
    git(host, "worktree", "add", str(wt_dir / "issue-70-bbbb"), "-b", "feat/issue-70-bbbb")
    text = tmp_config.read_text()
    assert "  worktrees_dir: .worktrees\n" in text
    tmp_config.write_text(
        text.replace("  worktrees_dir: .worktrees\n", f"  worktrees_dir: {wt_dir}\n")
    )
    config_mod.reset_config_cache()
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    use_local_forge(forge_root)
    forge = LocalForge(forge_root)
    return host, wt_dir, forge, forge.issue_create("t", "b")


def _ctx7(worktree: Path) -> StepContext:
    return StepContext(
        issue_number="7",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="develop",
        worktree_path=str(worktree),
        branch="feat/issue-7-aaaa",
        target_repo=REPO,
        issue_repo=REPO,
    )


@pytest.mark.parametrize("rel_dir", [".worktrees", ".claude/worktrees"])
def test_cleanup_removes_linked_worktree_and_branch_of_the_issue_only(
    tmp_path, tmp_config, use_local_forge, rel_dir
):
    host, wt_dir, forge, issue = _host_with_worktrees(tmp_path, tmp_config, use_local_forge, rel_dir)
    result = merge._cleanup_and_close_issue(
        _ctx7(wt_dir / "issue-7-aaaa"),
        wt_dir / "issue-7-aaaa",
        issue_client=forge,
        issue=issue,
        cross=False,
    )
    assert result is None
    listing = git(host, "worktree", "list", "--porcelain")
    assert "issue-7-" not in listing
    assert "issue-70-bbbb" in listing
    assert git(host, "branch", "--list", "feat/issue-7-*") == ""
    assert "feat/issue-70-bbbb" in git(host, "branch", "--list", "feat/issue-70-*")


def test_cleanup_reports_skipped_branch(tmp_path, tmp_config, use_local_forge, capsys):
    host, wt_dir, forge, issue = _host_with_worktrees(tmp_path, tmp_config, use_local_forge, ".worktrees")
    elsewhere = tmp_path / "elsewhere"
    git(host, "worktree", "add", str(elsewhere), "-b", "feat/issue-7-cccc")
    from issuesmith.verbs.finalize import cleanup_worktrees

    cleanup_worktrees(host, "7", worktrees_dir=wt_dir)
    out = capsys.readouterr().out
    assert "CLEANUP: skip branch feat/issue-7-cccc" in out
    assert "CLEANUP: removed branch feat/issue-7-aaaa" in out


def test_cleanup_cross_repo_removes_target_clone_worktree(tmp_path):
    from issuesmith.verbs.finalize import cleanup_worktrees

    root = tmp_path / "root"
    root.mkdir()
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-b", "main")
    _identity(clone)
    commit_file(clone, "base.txt", "base\n")
    wt = tmp_path / "worktrees" / "issue-7-dddd"
    git(clone, "worktree", "add", str(wt), "-b", "feat/issue-7-dddd")
    cleanup_worktrees(root, "7", is_cross_repo=True, target_clone_path=clone)
    assert "issue-7-" not in git(clone, "worktree", "list", "--porcelain")
    assert git(clone, "branch", "--list", "feat/issue-7-*") == ""
