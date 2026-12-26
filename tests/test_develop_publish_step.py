"""Develop line publish step; only ``publish_pr`` is faked.

``rule_id`` values are literals, not the private map: they are the contract with ``andon.auto_answer``
config, a deliberate exception to reusing production tables.
"""

import subprocess

import pytest
import yaml

from issuesmith import config as config_mod
from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import publish
from issuesmith.ops.publish import PublishResult

URL = "https://example.test/pr/1"
REPO = "example/reference-host"
CASES = [
    ("REBASE_CONFLICT", URL, "blocked", "publish.rebase_conflict"),
    ("PUSH_DIVERGED", URL, "blocked", "publish.push_diverged"),
    ("NO_DIFF", URL, "blocked", "publish.no_diff"),
    ("DIRTY_WORKTREE", URL, "broken", "publish.dirty_worktree"),
    ("FETCH_FAILED", URL, "broken", "publish.fetch_failed"),
    ("DIFF_GATE_FAILED", URL, "broken", "publish.diff_gate_failed"),
    ("PUSH_FAILED", URL, "broken", "publish.push_failed"),
    ("PR_LIST_FAILED", URL, "broken", "publish.pr_list_failed"),
    ("PR_CREATE_FAILED", URL, "broken", "publish.pr_create_failed"),
    ("GIT_FAILED", URL, "broken", "publish.git_failed"),
    ("SOMETHING_ELSE", URL, "broken", "publish.unknown_status"),
    ("OK", "", "broken", "publish.pr_missing"),
]


def git(cwd, *args):
    run = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return run.stdout.strip()


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.wt = tmp_path / "wt"
        self.wt.mkdir()
        git(self.wt, "init", "-q", "-b", "feat")
        (self.wt / "a.txt").write_text("a\n")
        for args in (("config", "user.name", "t"), ("config", "user.email", "t@e.test"), ("add", "a.txt")):
            git(self.wt, *args)
        git(self.wt, "commit", "-qm", "first")
        self.calls, self.result = [], PublishResult("OK", URL)
        monkeypatch.setattr(publish, "publish_pr", self.fake)

    def fake(self, worktree, **kw):
        subject, dirty = git(worktree, "log", "-1", "--format=%s"), git(worktree, "status", "-s", "-uno")
        self.calls.append({**kw, "subject": subject, "dirty": dirty})
        return self.result

    def run(self, **over):
        f = dict(issue_number="7", base_branch="main", handler_name="h", is_cross_repo="false", target_clone_path="")
        f |= dict(source="s", workflow_name="w", worktree_path=str(self.wt), branch="feat", target_repo=REPO)
        f |= dict(issue_repo=REPO) | over
        return publish.run(StepContext(**f), StepConfig(module="issuesmith.lines.develop.publish"))


@pytest.fixture
def env(tmp_path, monkeypatch, tmp_config):
    return Env(tmp_path, monkeypatch)


@pytest.mark.parametrize(("status", "url", "kind", "rule_id"), CASES)
def test_failure_status_maps_to_andon(env, status, url, kind, rule_id):
    env.result = PublishResult(status, url)
    result = env.run()
    assert (result.status, result.andon.kind, result.andon.rule_id) == ("andon", kind, rule_id)
    assert status in result.andon.summary


def test_ok_with_pr_url_is_done_and_prints_url(env, capsys):
    result = env.run()
    assert (result.status, result.markers) == ("done", ["PUBLISH_DONE"])
    assert URL in capsys.readouterr().out


def test_target_without_pr_skips_publish(env, tmp_config):
    data = yaml.safe_load(tmp_config.read_text()) | {"target_remotes": {REPO: str(env.wt)}}
    tmp_config.write_text(yaml.safe_dump(data, sort_keys=False))
    config_mod.reset_config_cache()
    result = env.run()
    assert (result.status, result.markers, env.calls) == ("done", ["PUBLISH_DONE"], [])


def test_gate_autofixes_are_committed_but_untracked_files_are_not(env):
    (env.wt / "a.txt").write_text("fixed\n")
    (env.wt / "new.txt").write_text("new\n")
    assert env.run().status == "done"
    assert (env.calls[0]["subject"], env.calls[0]["dirty"]) == ("Apply gate auto-fixes", "")
    assert "new.txt" not in git(env.wt, "ls-tree", "-r", "--name-only", "HEAD")


def test_gate_autofix_commit_failure_raises_andon(env, tmp_path):
    hook = tmp_path / "hooks" / "pre-commit"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git(env.wt, "config", "core.hooksPath", str(hook.parent))
    (env.wt / "a.txt").write_text("fixed\n")
    result = env.run()
    assert (result.andon.kind, result.andon.rule_id) == ("broken", "publish.autofix_commit_failed")
    assert env.calls == []


@pytest.mark.parametrize(("cross", "target"), [("true", "example/other"), ("false", REPO)])
def test_pr_and_issue_repository(env, cross, target):
    env.run(is_cross_repo=cross, target_repo=target)
    assert (env.calls[0]["repo"], env.calls[0]["issue_repo"]) == (target, REPO)
