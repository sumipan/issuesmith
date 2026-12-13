"""BaseFreshnessGate.fix falls back to rebase and reports failure; _run_pytest has a timeout."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.gates import NON_REPAIRABLE_RULE_IDS, is_non_repairable_rule_id
from issuesmith.gates import worktree as wt


def _configure_git(repo: Path) -> None:
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(
            ["git", "-C", str(repo), "config", key, value],
            check=True,
            capture_output=True,
        )


def _freshness_git_triple(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Bare origin, seed clone (advances main), and work clone. Refs #9824."""
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _configure_git(seed)
    (seed / "f.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "f.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)

    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _configure_git(work)
    return origin, seed, work


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@t"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "t"],
        check=True,
        capture_output=True,
    )
    (repo / "README").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def _proc(rc: int, stderr: str = "", stdout: str = "") -> MagicMock:
    return MagicMock(returncode=rc, stdout=stdout, stderr=stderr)


def _calls(mock) -> list[list[str]]:
    return [list(c.args[0]) for c in mock.call_args_list]


def test_fetch_transient_exhausted_is_non_repairable():
    assert "base_freshness.fetch_transient_exhausted" in NON_REPAIRABLE_RULE_IDS
    assert is_non_repairable_rule_id("base_freshness.fetch_transient_exhausted")


def test_fix_rebases_when_origin_main_advances_without_merge(tmp_path: Path) -> None:
    """Refs #9818 — catch up via rebase only (no git merge subprocess)."""
    from issuesmith.gates.base import ContractInput

    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(
            ["git", "-C", str(seed), "config", key, value],
            check=True,
            capture_output=True,
        )
    (seed / "README").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(
            ["git", "-C", str(repo), "config", key, value],
            check=True,
            capture_output=True,
        )
    subprocess.run(
        ["git", "-C", str(repo), "fetch", "origin", "main:refs/remotes/origin/main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat"], check=True, capture_output=True)

    (seed / "README").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "advance"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "fetch", "origin", "main:refs/remotes/origin/main"],
        check=True,
        capture_output=True,
    )

    gate = wt.BaseFreshnessGate(repo, "main")
    recorded: list[list[str]] = []
    original_run = subprocess.run

    def recording_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            recorded.append(list(cmd))
        return original_run(cmd, *args, **kwargs)

    with patch.object(wt.subprocess, "run", side_effect=recording_run):
        gate.fix(ContractInput(body=""))

    origin_main = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "origin/main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head == origin_main
    assert not any("merge" in cmd for cmd in recorded)


def test_fix_rebase_conflict_aborts_and_raises(tmp_path: Path):
    gate = wt.BaseFreshnessGate(tmp_path, "main")
    seq = [_proc(1, "CONFLICT (content): CHANGELOG.md"), _proc(0)]
    with patch.object(wt.subprocess, "run", side_effect=seq) as run:
        with pytest.raises(RuntimeError, match="base_freshness auto-fix failed"):
            gate.fix(MagicMock())
    assert _calls(run)[-1] == ["git", "rebase", "--abort"]


def _merge_origin_main_into_work(seed: Path, work: Path) -> str:
    """Diverge feat from main, merge origin/main on work; return merge commit abbrev SHA."""
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat"], check=True, capture_output=True)
    (work / "feat.txt").write_text("feat\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "feat.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "feat"],
        check=True,
        capture_output=True,
    )
    (seed / "main.txt").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "main.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "advance main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "fetch", "origin", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work), "merge", "origin/main", "-m", "merge main"],
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(work), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_check_reports_merge_commit_as_repairable(tmp_path: Path) -> None:
    """refs #9824 AC1 — merge commit on the work branch is a single repairable violation."""
    _, seed, work = _freshness_git_triple(tmp_path)
    merge_abbrev = _merge_origin_main_into_work(seed, work)
    violations = wt.BaseFreshnessGate(work, "main").check("", [])
    assert len(violations) == 1
    v = violations[0]
    assert v.rule_id == "base_freshness.merge_commit"
    assert v.severity == "fail"
    assert v.auto_fixable is False
    assert merge_abbrev in v.message
    assert "git rebase origin/main" in v.message
    assert not is_non_repairable_rule_id(v.rule_id)


def test_check_reports_only_merge_commit_when_also_behind(tmp_path: Path) -> None:
    """refs #9824 AC2 — merge violation wins when the branch is also behind origin/main."""
    _, seed, work = _freshness_git_triple(tmp_path)
    _merge_origin_main_into_work(seed, work)
    (seed / "g.txt").write_text("later\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "g.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "main moves again"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)
    violations = wt.BaseFreshnessGate(work, "main").check("", [])
    assert [x.rule_id for x in violations] == ["base_freshness.merge_commit"]


def test_check_ignores_merge_commits_on_base(tmp_path: Path) -> None:
    """refs #9824 AC3 — merge commits already on origin/main are not reported."""
    origin, seed, _work_unused = _freshness_git_triple(tmp_path)
    subprocess.run(
        ["git", "-C", str(seed), "checkout", "-b", "topic"],
        check=True,
        capture_output=True,
    )
    (seed / "topic.txt").write_text("t\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "topic.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "topic"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "checkout", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "merge", "topic", "-m", "merge topic"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)

    work = tmp_path / "work2"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _configure_git(work)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat"], check=True, capture_output=True)
    (work / "w.txt").write_text("w\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "w.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "work only"],
        check=True,
        capture_output=True,
    )
    assert wt.BaseFreshnessGate(work, "main").check("", []) == []


def test_check_reports_behind_base_without_merge_commit(tmp_path: Path) -> None:
    """refs #9824 AC4 — lag without merge commits yields behind_base only."""
    _, seed, work = _freshness_git_triple(tmp_path)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat"], check=True, capture_output=True)
    (work / "only.txt").write_text("o\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "only.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "feat only"],
        check=True,
        capture_output=True,
    )
    (seed / "ahead.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "ahead.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "main ahead"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"], check=True, capture_output=True)
    violations = wt.BaseFreshnessGate(work, "main").check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "base_freshness.behind_base"
    assert violations[0].auto_fixable is True


