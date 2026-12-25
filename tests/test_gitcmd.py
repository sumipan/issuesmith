import os
import subprocess

from issuesmith.gitcmd import run_git


def test_run_git_returns_result_for_success_and_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CEILING_DIRECTORIES"):
        monkeypatch.delenv(var, raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    ok = run_git(tmp_path, "rev-parse", "--is-inside-work-tree")
    assert ok.returncode == 0
    assert ok.stdout.strip() == "true"

    missing = run_git(tmp_path, "rev-parse", "--verify", "--quiet", "refs/heads/does-not-exist")
    assert missing.returncode != 0

    bad = run_git(tmp_path, "no-such-subcommand")
    assert bad.returncode != 0
    assert bad.stderr
