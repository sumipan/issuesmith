"""Tests for the PR path of ``lines.develop.merge.run`` that the local forge can reach.

Real git repositories under ``tmp_path``: a bare origin, a clone as worktree and a
separate plain directory as the ``LocalForge`` root. Because that root is not a git
repository, the forge reports ``mergeable: UNKNOWN`` and no merge commit, which is what
the unknown-state and merge-commit fallback tests rely on. Hooks in the bare origin are
shell scripts; they keep their counters in files under ``tmp_path``. Redo steps are
small real modules written in ``tmp_path`` and configured as steps.

Left out because ``LocalForge`` cannot express them: rerun of failed Actions jobs and the
``merge.ci_rerun_passed`` comment (``run_get`` always raises, checks never have an Actions
URL), the pending-check wait and its timeout through ``run`` (``pr_checks`` always
completes), ``required status check`` and ``405`` / ``Base branch was modified`` errors
from ``merge_pr`` (``pr_merge`` never raises them), git failures straight after a
successful fetch, and cross-repo cleanup.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest
import yaml
from ghdag.forge import LocalForge

from issuesmith import config as config_mod
from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import merge
from issuesmith.verbs.finalize import read_result

REPO = "example/reference-host"
BRANCH = "feat/issue-1-abc"

REDO_TEMPLATE = """\
import subprocess
from pathlib import Path

from issuesmith.contract import Andon, StepResult

COUNT = Path(@COUNT@)


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=redo", "-c", "user.email=redo@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def commit(ctx, name, text):
    wt = Path(ctx.worktree_path)
    (wt / name).write_text(text)
    git(wt, "add", name)
    git(wt, "commit", "-m", "redo " + name)


def run(ctx, step):
    n = (len(COUNT.read_text()) if COUNT.exists() else 0) + 1
    COUNT.write_text("x" * n)
@BODY@
    return StepResult(status="done", markers=[])
"""


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _identity(repo: Path) -> None:
    git(repo, "config", "user.name", "tester")
    git(repo, "config", "user.email", "tester@example.invalid")


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


def edit_config(path: Path, **top) -> None:
    data = yaml.safe_load(path.read_text())
    data.update(top)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config_mod.reset_config_cache()


class Setup:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_config: Path, use_local_forge
    ):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.tmp_config = tmp_config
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
        config_mod.reset_config_cache()
        use_local_forge(self.forge_root)
        for name in ("GHDAG_REDO_ATTEMPT", "GHDAG_REDO_REASON_PATH", "GHDAG_REDO_PREVIOUS_RESULT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(merge, "_CHECK_WAIT_SECONDS", 0)
        monkeypatch.setattr(merge, "_STATE_WAIT_SECONDS", 0)
        self.forge = LocalForge(self.forge_root)
        self.issue = self.forge.issue_create("t", "b")

    def ctx(self, worktree: str | Path | None = None, issue: int | None = None) -> StepContext:
        return StepContext(
            issue_number=str(issue or self.issue), base_branch="main", handler_name="develop",
            is_cross_repo="false", target_clone_path="", source="", workflow_name="develop",
            worktree_path=str(worktree or self.worktree), branch=BRANCH,
            target_repo=REPO, issue_repo=REPO,
        )

    def run(self, ctx: StepContext | None = None, **step_kwargs):
        step = StepConfig(module="issuesmith.lines.develop.merge", **step_kwargs)
        return merge.run(ctx or self.ctx(), step)

    def origin_ref(self, ref: str) -> str:
        return git(self.origin, "rev-parse", ref)

    def push_branch(self) -> None:
        git(self.worktree, "push", "origin", BRANCH)

    def move_base(self, name: str, text: str) -> None:
        commit_file(self.other, name, text)
        git(self.other, "push", "origin", "main")

    def hook(self, name: str, script: str) -> None:
        # a global core.hooksPath would hide the repository's own hooks
        git(self.origin, "config", "core.hooksPath", str(self.origin / "hooks"))
        path = self.origin / "hooks" / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)

    def create_pr(self, **record) -> int:
        """Open a PR in the forge; ``record`` overrides fields of the stored pull record."""
        self.push_branch()
        self.forge.pr_create("main", BRANCH, "existing", "body", repo=REPO)
        number = self.forge.pr_list(state="all", repo=REPO)[0]["number"]
        path = self.forge_root / ".forge" / "pulls" / f"{number}.json"
        data = json.loads(path.read_text())
        data.update(record)
        path.write_text(json.dumps(data))
        return number

    def add_redo_step(self, name: str, body: str = "", source: str | None = None) -> Path:
        """Configure step ``fixup`` as a module ``name`` in tmp_path; return its count file."""
        count = self.tmp_path / f"{name}.count"
        mods = self.tmp_path / "mods"
        mods.mkdir(exist_ok=True)
        if source is None:
            source = REDO_TEMPLATE.replace("@COUNT@", repr(str(count))).replace("@BODY@", body)
        (mods / f"{name}.py").write_text(source)
        self.monkeypatch.syspath_prepend(str(mods))
        self.monkeypatch.delitem(sys.modules, name, raising=False)
        steps = yaml.safe_load(self.tmp_config.read_text())["steps"]
        steps["fixup"] = {"module": name}
        edit_config(self.tmp_config, steps=steps)
        return count

    def pr_state(self) -> dict:
        number = self.forge.pr_list(state="all", repo=REPO)[0]["number"]
        return self.forge.pr_get(number, repo=REPO)


@pytest.fixture
def setup(tmp_path, monkeypatch, tmp_config, use_local_forge):
    return Setup(tmp_path, monkeypatch, tmp_config, use_local_forge)


def ran(count: Path) -> int:
    return len(count.read_text()) if count.exists() else 0


# -- unknown merge state (behavior 6) ---------------------------------------------------


def test_unknown_state_with_clean_merge_tree_goes_ahead(setup, monkeypatch):
    monkeypatch.setattr(merge, "_STATE_WAIT_SECONDS", 0.001)  # exercise the poll pause

    result = setup.run()

    assert result.status == "done"
    pull = setup.pr_state()
    assert pull["mergedAt"]
    assert str(setup.forge.issue_get(setup.issue)["state"]).lower() == "closed"


def test_unknown_state_with_conflicting_merge_tree_is_not_mergeable(setup, tmp_path):
    # once the branch is pushed, origin main gets a commit that conflicts with it
    flag = tmp_path / "hook.flag"
    index = tmp_path / "hook.index"
    setup.hook(
        "post-receive",
        f"""[ -e {flag} ] && exit 0
touch {flag}
export GIT_AUTHOR_NAME=h GIT_AUTHOR_EMAIL=h@example.invalid
export GIT_COMMITTER_NAME=h GIT_COMMITTER_EMAIL=h@example.invalid
export GIT_INDEX_FILE={index}
git read-tree refs/heads/main
blob=$(echo other | git hash-object -w --stdin)
git update-index --add --cacheinfo 100644,$blob,feature.txt
tree=$(git write-tree)
c=$(git commit-tree $tree -p refs/heads/main -m conflicting)
git update-ref refs/heads/main $c
""",
    )

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.not_mergeable"
    assert not setup.pr_state()["mergedAt"]
    assert str(setup.forge.issue_get(setup.issue)["state"]).lower() == "open"


def test_stored_not_mergeable_state_is_not_mergeable(setup):
    setup.create_pr(mergeable=False)

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.not_mergeable"
    assert not setup.pr_state()["mergedAt"]


# -- merge commit fallback (behavior 3) -------------------------------------------------


@pytest.mark.parametrize("method, expect_base_sha", [("squash", True), ("merge", False)])
def test_merge_commit_fallback_when_forge_has_none(setup, method, expect_base_sha):
    edit_config(setup.tmp_config, merge_method=method)

    result = setup.run()

    assert result.status == "done"
    recorded = read_result(setup.forge, setup.issue)
    assert recorded["merge_commit"] == (setup.origin_ref("main") if expect_base_sha else "-")
    assert recorded["pr"] != "-"


# -- catch-up failures (behavior 5) -----------------------------------------------------


def test_catch_up_rebase_conflict_raises_andon(setup):
    setup.move_base("feature.txt", "other\n")
    before = setup.origin_ref("main")

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.rebase_conflict"
    assert "feature.txt" in result.andon.summary
    assert setup.origin_ref("main") == before
    assert setup.forge.pr_list(state="all", repo=REPO) == []


def test_catch_up_rejected_lease_push_raises_andon(setup):
    setup.push_branch()
    setup.hook(
        "pre-receive",
        f"""while read old new ref; do
  if [ "$ref" = "refs/heads/{BRANCH}" ]; then echo "branch is locked" >&2; exit 1; fi
done
""",
    )
    setup.move_base("moved.txt", "moved\n")
    pushed = setup.origin_ref(BRANCH)

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.push_rejected"
    assert BRANCH in result.andon.summary
    assert setup.origin_ref(BRANCH) == pushed
    assert setup.forge.pr_list(state="all", repo=REPO) == []


# -- redo on the PR path (behavior 7) ---------------------------------------------------


def test_pr_path_redo_reads_lease_from_origin_branch_and_calls_step(setup):
    setup.create_pr(mergeable=False)
    leased = setup.origin_ref(BRANCH)
    count = setup.add_redo_step(
        "redo_pr_lease",
        '    commit(ctx, "redo-%d.txt" % len(COUNT.read_text()), "r\\n")',
    )

    result = setup.run(redo_on_conflict="fixup")

    # the stored state never changes, so the attempts run out
    assert result.status == "andon"
    assert result.andon.rule_id == "merge.not_mergeable"
    assert "redo attempts=2" in result.andon.summary
    assert ran(count) == 2
    # each redo was pushed with the lease taken from origin/<branch>
    assert setup.origin_ref(BRANCH) != leased
    assert git(setup.origin, "show", f"{BRANCH}:redo-2.txt") == "r"
    assert git(setup.origin, "merge-base", "main", BRANCH) == setup.origin_ref("main")


def test_pr_path_redo_push_is_leased_to_origin_branch_read_before_the_redo(setup):
    setup.create_pr(mergeable=False)
    moved = setup.tmp_path / "mover"
    body = (
        "    if n == 1:\n"
        f"        git(COUNT.parent, 'clone', {str(setup.origin)!r}, {str(moved)!r})\n"
        f"        git({str(moved)!r}, 'checkout', {BRANCH!r})\n"
        f"        commit_in = Path({str(moved)!r})\n"
        "        (commit_in / 'moved.txt').write_text('m\\n')\n"
        f"        git({str(moved)!r}, 'add', 'moved.txt')\n"
        f"        git({str(moved)!r}, 'commit', '-m', 'moved')\n"
        f"        git({str(moved)!r}, 'push', 'origin', {BRANCH!r})\n"
        '    commit(ctx, "redo-%d.txt" % n, "r\\n")'
    )
    count = setup.add_redo_step("redo_pr_lease_moved", body)

    result = setup.run(redo_on_conflict="fixup")

    # origin/<branch> moved after the lease was read, so the leased push is refused
    assert result.status == "andon"
    assert result.andon.rule_id == "merge.redo_lease_failed"
    assert ran(count) == 1
    assert git(setup.origin, "show", f"{BRANCH}:moved.txt") == "m"


def test_pr_path_conflict_reject_prints_lease_from_origin_branch(setup, capsys):
    setup.create_pr(mergeable=False)
    leased = setup.origin_ref(BRANCH)

    result = setup.run(conflict="reject")

    assert result.status == "done"
    assert result.markers == []
    out = capsys.readouterr().out
    assert "rejected" in out
    assert f'"lease":"{leased}"' in out
    assert git(setup.worktree, "rev-parse", "HEAD") == setup.origin_ref("main")


# -- lease from an earlier redo, publish failure, PR lookup by title ---------------------


def _previous_redo_result(setup, lease: str) -> None:
    path = setup.tmp_path / "previous-result.md"
    path.write_text(f'```issuesmith-redo\n{{"step":"implement","lease":"{lease}"}}\n```\n')
    setup.monkeypatch.setenv("GHDAG_REDO_ATTEMPT", "1")
    setup.monkeypatch.setenv("GHDAG_REDO_PREVIOUS_RESULT", str(path))


def test_lease_from_previous_redo_result_is_used_to_push_the_branch(setup):
    setup.push_branch()
    _previous_redo_result(setup, setup.origin_ref(BRANCH))
    git(setup.worktree, "commit", "--amend", "-m", "redone")

    result = setup.run()

    assert result.status == "done"
    assert setup.origin_ref(BRANCH) == git(setup.worktree, "rev-parse", "HEAD")


def test_wrong_lease_from_previous_redo_result_raises_andon(setup):
    setup.push_branch()
    pushed = setup.origin_ref(BRANCH)
    _previous_redo_result(setup, "0" * 40)
    git(setup.worktree, "commit", "--amend", "-m", "redone")

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.redo_lease_failed"
    assert setup.origin_ref(BRANCH) == pushed


def test_publish_failure_raises_andon(setup):
    git(setup.worktree, "remote", "remove", "origin")

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.publish_failed"


def _rest_forge(setup) -> LocalForge:
    pulls_dir = setup.forge_root / ".forge" / "pulls"

    class Rest(LocalForge):
        def pr_merge(self, pr, **kwargs):
            # the forge root is not a git repository: land the head on origin main ourselves
            head = json.loads((pulls_dir / f"{pr}.json").read_text())["head"]
            git(setup.worktree, "push", "origin", f"{head}:main")
            return super().pr_merge(pr, **kwargs)

        def api_request(self, path, **kwargs):
            state = re.search(r"state=(\w+)", path)
            wanted = state.group(1) if state else "open"
            head = re.search(r"head=([^&]+)", path)
            head_ref = urllib.parse.unquote(head.group(1)).split(":")[-1] if head else None
            out = []
            for file in sorted(pulls_dir.glob("*.json"), key=lambda f: int(f.stem)):
                raw = json.loads(file.read_text())
                merged = bool(raw.get("mergedAt") or raw.get("merged"))
                pr_state = "closed" if merged or str(raw.get("state", "")).lower() in ("closed", "merged") else "open"
                if wanted != "all" and pr_state != wanted:
                    continue
                ref = raw.get("head") if isinstance(raw.get("head"), str) else (raw.get("head") or {}).get("ref")
                if head_ref is not None and ref != head_ref:
                    continue
                out.append({
                    "number": int(file.stem), "title": raw.get("title", ""), "body": raw.get("body", ""),
                    "state": pr_state, "head": {"ref": ref},
                })
            return out

    return Rest(setup.forge_root)


def _other_pr_is_not_taken(setup, monkeypatch, title: str, body: str) -> None:
    monkeypatch.setattr(merge, "get_forge", lambda *a, **k: _rest_forge(setup))
    git(setup.worktree, "push", "origin", f"{BRANCH}:other-branch")
    other = setup.forge.pr_create("main", "other-branch", title, body, repo=REPO)
    other_number = int(re.search(r"(\d+)\s*$", str(other)).group(1))

    result = setup.run()

    assert result.status == "done"
    pulls = {p["number"]: p for p in setup.forge.pr_list(state="all", repo=REPO)}
    assert len(pulls) == 2
    assert not setup.forge.pr_get(other_number, repo=REPO)["mergedAt"]
    assert str(pulls[other_number]["state"]).lower() == "open"
    (mine,) = [p for n, p in pulls.items() if n != other_number]
    assert mine["headRefName"] == BRANCH
    assert setup.forge.pr_get(mine["number"], repo=REPO)["mergedAt"]
    git(setup.origin, "merge-base", "--is-ancestor", setup.feature_sha, "main")
    assert str(setup.forge.issue_get(setup.issue)["state"]).lower() == "closed"


def test_pr_with_longer_number_in_title_is_not_taken(setup, monkeypatch):
    _other_pr_is_not_taken(setup, monkeypatch, f"work for #{setup.issue}2", "b")


def test_pr_from_other_branch_with_exact_number_in_title_is_not_taken(setup, monkeypatch):
    _other_pr_is_not_taken(setup, monkeypatch, f"work for #{setup.issue}", "b")


def test_pr_from_other_branch_with_refs_in_body_is_not_taken(setup, monkeypatch):
    _other_pr_is_not_taken(setup, monkeypatch, "neutral", f"Refs #{setup.issue}")


def test_catch_up_blocked_by_untracked_file_raises_andon(setup):
    setup.move_base("scratch.txt", "base\n")
    (setup.worktree / "scratch.txt").write_text("mine\n")

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.base_catch_up_failed"


@pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not bind root")
def test_failed_pr_creation_raises_andon(setup):
    pulls = setup.forge_root / ".forge" / "pulls"
    pulls.chmod(0o500)
    try:
        result = setup.run()
    finally:
        pulls.chmod(0o700)

    assert result.andon.rule_id == "merge.pr_create_failed"


class _RecordingClient:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def pr_merge(self, pr, **kwargs) -> None:
        self.calls.append({"pr": pr, **kwargs})


def test_merge_pr_without_method_uses_configured_merge_method(setup):
    from issuesmith.verbs.merge import merge_pr

    edit_config(setup.tmp_config, merge_method="squash")
    client = _RecordingClient()
    merge_pr(client, REPO, 7)
    assert client.calls[0]["method"] == "squash"
    merge_pr(client, REPO, 7, method="rebase")
    assert client.calls[1]["method"] == "rebase"
