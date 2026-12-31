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


# --- -z parsers on real git output -------------------------------------------------

import logging  # noqa: E402

import pytest  # noqa: E402

from issuesmith.gitcmd import (  # noqa: E402
    grep_z_lines,
    name_status_z_pairs,
    nul_fields,
    status_z_entries,
)

JP = "\u65e5\u672c.md"
SPACE = "a b.txt"
QUOTE = 'q"x.txt'


@pytest.fixture
def z_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CEILING_DIRECTORIES"):
        monkeypatch.delenv(var, raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in (JP, SPACE, QUOTE, "old.txt"):
        (tmp_path / name).write_text("needle\n", encoding="utf-8")
    run_git(tmp_path, "add", "-A")
    run_git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", "x")
    run_git(tmp_path, "mv", "old.txt", "new.txt")
    (tmp_path / "untracked.txt").write_text("u\n")
    return tmp_path


def test_nul_fields_returns_literal_names(z_repo):
    out = run_git(z_repo, "ls-files", "-z").stdout
    assert set(nul_fields(out)) == {JP, SPACE, QUOTE, "new.txt"}


def test_status_z_entries_returns_literal_names_and_rename_target(z_repo):
    entries = status_z_entries(run_git(z_repo, "status", "--porcelain", "-z").stdout)
    paths = [p for _xy, p in entries]
    assert "new.txt" in paths and "old.txt" not in paths
    assert ("??", "untracked.txt") in entries


def test_grep_z_lines_returns_path_and_body(z_repo):
    out = run_git(z_repo, "grep", "-n", "-z", "needle").stdout
    rows = grep_z_lines(out)
    assert {p for p, _ in rows} >= {JP, SPACE, QUOTE}
    assert all(body == "needle" for _p, body in rows)


def test_name_status_z_pairs_returns_literal_names(z_repo):
    (z_repo / JP).write_text("changed\n", encoding="utf-8")
    out = run_git(z_repo, "diff", "--name-status", "-z", "--no-renames").stdout
    assert ("M", JP) in name_status_z_pairs(out)


def test_parsers_warn_on_malformed_input(caplog):
    with caplog.at_level(logging.WARNING, logger="issuesmith.gitcmd"):
        assert status_z_entries("M\0") == []
        assert grep_z_lines("nonul") == []
        assert name_status_z_pairs("M\0") == []
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3
    assert nul_fields("a\0\0b\0") == ["a", "b"]


def test_grep_z_lines_skips_binary_match_line_and_keeps_next_record():
    out = "a.txt\0 1\0see foo\nBinary file b.bin matches\nc.txt\0 1\0see foo\n"
    assert grep_z_lines(out) == [("a.txt", "see foo"), ("c.txt", "see foo")]
    assert grep_z_lines("Binary file b.bin matches\n") == []
