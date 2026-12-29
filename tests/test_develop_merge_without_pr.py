"""Tests for the no-PR merge path of ``lines.develop.merge.run``: push races and redo.

Same real-git setup as ``test_develop_merge_checks_wait`` (bare origin, clone as
worktree, plain directory as ``LocalForge`` root, redo steps written as real modules in
``tmp_path``), plus ``target_remotes`` in the config so the merge goes without a PR. A
``pre-receive`` hook in the origin rejects pushes to ``main`` and counts them in a file
under ``tmp_path``.

Left out because ``LocalForge`` cannot express them: rerun of failed Actions jobs and the
``merge.ci_rerun_passed`` comment (``run_get`` always raises), the pending-check wait
through ``run`` (``pr_checks`` always completes), ``required status check`` and ``405``
errors from ``merge_pr`` (``pr_merge`` never raises them), git failures straight after a
successful fetch, and cross-repo cleanup.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from issuesmith.verbs.finalize import write_result
from test_develop_merge_checks_wait import (
    REPO,
    _identity,
    commit_file,
    edit_config,
    git,
    ran,
)
from test_develop_merge_checks_wait import Setup as PrSetup

needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not bind root")


class Setup(PrSetup):
    def __init__(self, tmp_path, monkeypatch, tmp_config, use_local_forge):
        super().__init__(tmp_path, monkeypatch, tmp_config, use_local_forge)
        edit_config(tmp_config, target_remotes={REPO: str(self.origin)})
        self.gone = tmp_path / "gone"

    def reject_main_pushes(self, limit: int) -> Path:
        """Reject the first ``limit`` pushes to main; return the file that counts them."""
        counter = self.tmp_path / "pushes.count"
        self.hook(
            "pre-receive",
            f"""while read old new ref; do
  if [ "$ref" = "refs/heads/main" ]; then
    n=$(cat {counter} 2>/dev/null || echo 0)
    n=$((n+1))
    echo $n > {counter}
    if [ $n -le {limit} ]; then echo "declined by hook" >&2; exit 1; fi
  fi
done
""",
        )
        return counter


@pytest.fixture
def setup(tmp_path, monkeypatch, tmp_config, use_local_forge):
    return Setup(tmp_path, monkeypatch, tmp_config, use_local_forge)


# -- lost push race (behavior 4) --------------------------------------------------------


def test_lost_push_race_is_retried_and_succeeds(setup):
    pushes = setup.reject_main_pushes(limit=1)

    result = setup.run()

    assert result.status == "done"
    assert pushes.read_text().strip() == "2"
    assert git(setup.origin, "show", "main:feature.txt") == "feature"


def test_push_rejected_on_every_attempt_stops_after_three_pushes(setup):
    pushes = setup.reject_main_pushes(limit=999)
    before = setup.origin_ref("main")

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.push_rejected"
    assert "3 times" in result.andon.summary
    assert pushes.read_text().strip() == "3"
    assert setup.origin_ref("main") == before


# -- redo on conflict (behavior 7) ------------------------------------------------------


def test_redo_step_resolves_rebase_conflict(setup):
    setup.move_base("feature.txt", "other\n")
    count = setup.add_redo_step("redo_resolves", '    commit(ctx, "redo.txt", "redo\\n")')

    result = setup.run(redo_on_conflict="fixup")

    assert result.status == "done"
    assert "MERGE_DONE" in result.markers
    assert ran(count) == 1
    assert git(setup.origin, "show", "main:redo.txt") == "redo"
    assert git(setup.origin, "show", "main:feature.txt") == "other"


def test_redo_attempts_used_up_say_so(setup):
    setup.move_base("feature.txt", "other\n")
    before = setup.origin_ref("main")
    # every redo brings back the original commit, which conflicts with the moved base
    count = setup.add_redo_step(
        "redo_same_conflict",
        f'    git(Path(ctx.worktree_path), "reset", "--hard", "{setup.feature_sha}")',
    )

    result = setup.run(redo_on_conflict="fixup")

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.rebase_conflict"
    assert "redo attempts=2" in result.andon.summary
    assert ran(count) == 2
    assert setup.origin_ref("main") == before


def test_redo_module_without_run_fails(setup):
    setup.move_base("feature.txt", "other\n")
    count = setup.add_redo_step("redo_no_run", source="VALUE = 1\n")

    result = setup.run(redo_on_conflict="fixup")

    assert result.andon.rule_id == "merge.redo_failed"
    assert "no run()" in result.andon.summary
    assert ran(count) == 0


def test_redo_step_that_raises_fails(setup):
    setup.move_base("feature.txt", "other\n")
    count = setup.add_redo_step("redo_raises", '    raise RuntimeError("redo boom")')

    result = setup.run(redo_on_conflict="fixup")

    assert result.andon.rule_id == "merge.redo_failed"
    assert "redo boom" in result.andon.summary
    assert ran(count) == 1


def test_redo_step_andon_is_the_result(setup):
    setup.move_base("feature.txt", "other\n")
    body = (
        '    return StepResult(status="andon", andon=Andon('
        'kind="decision", rule_id="redo.custom", summary="needs a human"))'
    )
    count = setup.add_redo_step("redo_andon", body)

    result = setup.run(redo_on_conflict="fixup")

    assert result.andon.rule_id == "redo.custom"
    assert result.andon.summary == "needs a human"
    assert ran(count) == 1


def test_redo_step_returning_something_else_fails(setup):
    setup.move_base("feature.txt", "other\n")
    count = setup.add_redo_step("redo_wrong_type", "    return 42")

    result = setup.run(redo_on_conflict="fixup")

    assert result.andon.rule_id == "merge.redo_failed"
    assert "non-StepResult" in result.andon.summary
    assert ran(count) == 1


def test_redo_target_that_is_not_configured_fails(setup):
    setup.move_base("feature.txt", "other\n")

    result = setup.run(redo_on_conflict="ghost")

    assert result.andon.rule_id == "merge.redo_failed"
    assert "ghost" in result.andon.summary


# -- failures around the merge ----------------------------------------------------------


def test_unreachable_origin_fails_before_merging(setup):
    git(setup.worktree, "remote", "set-url", "origin", str(setup.gone))

    assert setup.run().andon.rule_id == "merge.count_commits_failed"


def test_push_failure_other_than_a_lost_race_raises_andon(setup):
    git(setup.worktree, "config", "remote.origin.pushurl", str(setup.gone))
    before = setup.origin_ref("main")

    # not a conflict, so a configured redo step is not used either
    result = setup.run(redo_on_conflict="fixup")

    assert result.andon.rule_id == "merge.direct_merge_failed"
    assert setup.origin_ref("main") == before


def test_rebase_blocked_by_untracked_file_raises_andon(setup):
    setup.move_base("scratch.txt", "base\n")
    (setup.worktree / "scratch.txt").write_text("mine\n")

    assert setup.run().andon.rule_id == "merge.direct_merge_failed"


def test_gate_autofix_commit_failure_raises_andon(setup):
    hooks = setup.tmp_path / "failing-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    git(setup.worktree, "config", "core.hooksPath", str(hooks))
    (setup.worktree / "base.txt").write_text("fixed\n")

    assert setup.run().andon.rule_id == "merge.autofix_commit_failed"


@needs_non_root
def test_failed_issue_comment_raises_andon(setup):
    comments = setup.forge_root / ".forge" / "issues"
    comments.chmod(0o500)
    try:
        result = setup.run()
    finally:
        comments.chmod(0o700)

    assert result.andon.rule_id == "merge.comment_failed"


def test_relative_worktree_path_is_taken_from_the_config_root(setup):
    result = setup.run(setup.ctx("work"))

    assert result.status == "done"
    assert git(setup.origin, "show", "main:feature.txt") == "feature"


# -- missing worktree with an earlier result ---------------------------------------------


def test_missing_worktree_with_a_pr_but_no_merge_commit_raises_andon(setup):
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="https://h/o/r/pull/7",
                 merge_commit="-", version="-")

    assert setup.run(setup.ctx(setup.gone)).andon.rule_id == "merge.worktree_missing"


def test_missing_worktree_reports_why_the_merge_commit_cannot_be_checked(setup):
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="-",
                 merge_commit=setup.feature_sha, version="-")

    result = setup.run(setup.ctx(setup.gone))

    # the config root is not a git repository, so the lookup fails with git's message
    assert result.andon.rule_id == "merge.worktree_missing"
    assert "git" in result.andon.summary.lower()


def test_merge_commit_that_is_known_but_not_on_base_raises_andon(setup):
    host = setup.tmp_path
    git(host, "init", "-b", "main")
    _identity(host)
    git(host, "remote", "add", "origin", str(setup.origin))
    stray = commit_file(host, "stray.txt", "stray\n")
    write_result(setup.forge, setup.issue, target_repo=REPO, pr="-", merge_commit=stray, version="-")

    result = setup.run(setup.ctx(setup.gone))

    assert result.andon.rule_id == "merge.worktree_missing"
    assert stray in result.andon.summary
