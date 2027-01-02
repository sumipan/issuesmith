"""``PrScopeGate.check`` and ``fix`` against a real git worktree."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.gates.base import ContractInput
from issuesmith.gates.pr_scope import PrScopeGate


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )


@pytest.fixture
def wt(tmp_config, tmp_path) -> Path:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    _git(seed, "checkout", "-b", "main")
    (seed / "README.md").write_text("hi\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "origin", "main")
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-b", "feat/x")
    return work


def _write(wt: Path, name: str, text: str = "x\n") -> None:
    (wt / name).parent.mkdir(parents=True, exist_ok=True)
    (wt / name).write_text(text)


def _commit(wt: Path, *names: str) -> None:
    for n in names:
        _write(wt, n)
    _git(wt, "add", *names)
    _git(wt, "commit", "-m", "work")


def _gate(wt: Path, allow=("src/**",)) -> PrScopeGate:
    return PrScopeGate(wt, list(allow), "main")


def _by_loc(violations):
    return {v.location: v for v in violations}


def test_in_scope_files_are_clean(wt):
    _commit(wt, "src/a.py")
    _write(wt, "src/b.py")
    assert _gate(wt).check("", []) == []


def test_committed_and_uncommitted_out_of_allow_become_widen_hints(wt):
    _commit(wt, "docs/a.md")
    _write(wt, "notes.txt")
    got = _by_loc(_gate(wt).check("", []))
    assert set(got) == {"docs/a.md", "notes.txt"}
    for loc, v in got.items():
        assert v.rule_id == "pr_scope.out_of_allow"
        assert v.fix_hint == f"widen:{loc}"
        assert v.auto_fixable is False
        assert v.severity == "fail"


def test_untracked_forbidden_is_auto_fixable(wt):
    _write(wt, "run.pid")
    (v,) = _gate(wt).check("", [])
    assert v.rule_id == "pr_scope.untracked_forbidden"
    assert v.auto_fixable is True
    assert v.location == "run.pid"
    assert v.fix_hint == "rm -- run.pid"


def test_committed_forbidden_stays_forbidden_path(wt):
    _commit(wt, "data.jsonl")
    (v,) = _gate(wt).check("", [])
    assert v.rule_id == "pr_diff_scope.forbidden_path"
    assert v.auto_fixable is False
    assert v.location == "data.jsonl"


def test_jobs_and_logs_paths_are_not_reported(wt):
    _write(wt, "jobs/x.jsonl")
    _write(wt, "logs/y.lock")
    assert _gate(wt).check("", []) == []


def test_explicit_derived_allow_path_is_not_out_of_allow(wt):
    _commit(wt, "docs/a.md")
    got = PrScopeGate(wt, ["src/**"], "main", derived_allow_paths=["docs/a.md"]).check("", [])
    assert all(v.rule_id != "pr_scope.out_of_allow" for v in got)


def test_tests_file_outside_allow_not_on_base_is_reported(wt):
    _commit(wt, "tests/test_new.py")
    (v,) = _gate(wt).check("", [])
    assert v.rule_id == "pr_scope.out_of_allow"
    assert v.message.endswith("(not on base)")
    assert v.fix_hint == "widen:tests/test_new.py"


def test_fix_removes_only_untracked_forbidden_files(wt):
    _commit(wt, "data.jsonl")
    _write(wt, "run.pid")
    _write(wt, "sub/x.lock")
    _write(wt, "notes.txt")
    inp = ContractInput.__new__(ContractInput)
    assert _gate(wt).fix(inp) is inp
    assert not (wt / "run.pid").exists()
    assert not (wt / "sub/x.lock").exists()
    assert (wt / "data.jsonl").exists()
    assert (wt / "notes.txt").exists()


def test_committed_delete_outside_allow_is_reported(wt):
    _git(wt, "rm", "-q", "README.md")
    _git(wt, "commit", "-m", "rm")
    got = _gate(wt).check("", [])
    assert [(v.rule_id, v.location) for v in got] == [("pr_scope.out_of_allow", "README.md")]
    assert "(deleted)" in got[0].message


def test_uncommitted_delete_outside_allow_is_reported(wt):
    (wt / "README.md").unlink()
    got = _gate(wt).check("", [])
    assert [(v.rule_id, v.location) for v in got] == [("pr_scope.out_of_allow", "README.md")]
    assert "(deleted)" in got[0].message


@pytest.mark.parametrize("commit", [True, False])
def test_rename_out_of_place_reports_old_path(wt, commit):
    _write(wt, "src/keep.py")
    _git(wt, "mv", "README.md", "src/README.md")
    if commit:
        _git(wt, "commit", "-m", "mv")
    got = _by_loc(_gate(wt).check("", []))
    assert set(got) == {"README.md"}


@pytest.mark.parametrize("commit", [True, False])
def test_delete_inside_allow_is_clean(wt, commit):
    _commit(wt, "src/a.py")
    _git(wt, "push", "origin", "feat/x")
    _git(wt, "fetch", "origin")
    _git(wt, "rm", "-q", "src/a.py")
    if commit:
        _git(wt, "commit", "-m", "rm")
    assert _gate(wt).check("", []) == []


def test_delete_under_jobs_is_ignored(wt, tmp_path):
    seed = tmp_path / "seed"
    _write(seed, "jobs/x.txt")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "jobs")
    _git(seed, "push", "origin", "main")
    _git(wt, "pull", "origin", "main")
    _git(wt, "rm", "-q", "jobs/x.txt")
    _git(wt, "commit", "-m", "rm")
    assert _gate(wt).check("", []) == []


def test_file_added_on_base_after_branch_point_is_not_deleted(wt, tmp_path):
    seed = tmp_path / "seed"
    _write(seed, "later.txt")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "later")
    _git(seed, "push", "origin", "main")
    _git(wt, "fetch", "origin")
    _write(wt, "src/a.py")
    assert _gate(wt).check("", []) == []


def test_unreadable_base_raises(wt):
    from issuesmith.gates import GateBuildError

    _commit(wt, "docs/a.md")
    with pytest.raises(GateBuildError, match="origin/no-such-branch"):
        PrScopeGate(wt, ["src/**"], "no-such-branch").check("", [])
