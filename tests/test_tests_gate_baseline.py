"""Tests for TestsGate baseline comparison (issue #3646)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import issuesmith.gates.worktree as wt
from issuesmith.config import ConfigError, load_config, reset_config_cache
from issuesmith.gates.worktree import (
    WORKTREE_GATES,
    TestsGate,
    _func_id,
    _parse_failed_ids,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=False,
    )


def _setup_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a minimal origin git repo and a clone. Returns (origin, clone)."""
    origin = tmp_path / "origin"
    clone = tmp_path / "clone"
    origin.mkdir()

    subprocess.run(
        ["git", "init", "-b", "main", str(origin)],
        capture_output=True, check=False,
    )
    _git(origin, "config", "user.email", "t@t.com")
    _git(origin, "config", "user.name", "T")
    (origin / "conftest.py").write_text("")
    _git(origin, "add", ".")
    _git(origin, "commit", "-m", "init")

    subprocess.run(
        ["git", "clone", str(origin), str(clone)],
        capture_output=True, check=False,
    )
    _git(clone, "config", "user.email", "t@t.com")
    _git(clone, "config", "user.name", "T")

    return origin, clone


def _commit(repo: Path, files: dict[str, str], message: str = "update") -> None:
    """Write files and create a commit in the given repo."""
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)


# ---------------------------------------------------------------------------
# AC-1: preexisting failure is non-blocking; only new failure is a Violation
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# AC-2: collection error (rc=2) triggers fail-safe violation
# ---------------------------------------------------------------------------


def test_collection_error_is_fail_safe(tmp_path: Path) -> None:
    """Import error in test file (rc=2) -> rule_id='tests.collection_error'."""
    _, clone = _setup_repo(tmp_path)

    _commit(clone, {
        "tests/test_bad_import.py": (
            "import nonexistent_module_xyz_ac2\n"
            "def test_x():\n"
            "    pass\n"
        ),
    })

    violations = TestsGate(clone, base_branch="main").check("", [])

    assert len(violations) == 1
    assert violations[0].rule_id == "tests.collection_error"


# ---------------------------------------------------------------------------
# AC-3: baseline worktree is cleaned up after check()
# ---------------------------------------------------------------------------


def test_baseline_worktree_cleaned_up(tmp_path: Path) -> None:
    """After check(), only the clone's main worktree remains in `git worktree list`."""
    origin, clone = _setup_repo(tmp_path)

    _commit(origin, {"tests/test_old.py": "def test_old():\n    assert False\n"})
    _git(clone, "fetch", "origin")
    _git(clone, "merge", "origin/main")
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"tests/test_new.py": "def test_new():\n    assert False\n"})

    TestsGate(clone, base_branch="main").check("", [])

    result = subprocess.run(
        ["git", "-C", str(clone), "worktree", "list", "--porcelain"],
        capture_output=True, text=True, check=False,
    )
    worktree_lines = [ln for ln in result.stdout.splitlines() if ln.startswith("worktree ")]
    assert len(worktree_lines) == 1
    assert str(clone) in worktree_lines[0]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["clone", "origin"]


# ---------------------------------------------------------------------------
# AC-5: all pass -> []; only preexisting -> []
# ---------------------------------------------------------------------------


def test_all_pass_returns_empty(tmp_path: Path) -> None:
    """All tests pass -> []."""
    _, clone = _setup_repo(tmp_path)

    _commit(clone, {"tests/test_pass.py": "def test_pass():\n    assert True\n"})

    assert TestsGate(clone, base_branch="main").check("", []) == []










# ---------------------------------------------------------------------------
# AC-6: two independent new failures give two Violations (no -x)
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# AC-7: no origin remote -> all failures are new with "baseline unavailable"
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# AC-8: space in parametrize ID is treated as one ID; preexisting -> []
# ---------------------------------------------------------------------------




def test_parse_failed_ids_space_in_param_is_single_id() -> None:
    """_parse_failed_ids does not split on spaces inside parameter brackets."""
    output = "FAILED tests/test_p.py::test_func[a b] - AssertionError: assert False"
    ids = _parse_failed_ids(output)
    assert ids == ["tests/test_p.py::test_func[a b]"]


# ---------------------------------------------------------------------------
# AC-9: WORKTREE_GATES["tests"] factory passes base_branch
# ---------------------------------------------------------------------------


def test_worktree_gates_tests_passes_base_branch(tmp_path: Path) -> None:
    """WORKTREE_GATES['tests'] passes base_branch to CommandTestsGate when declared."""
    from issuesmith.gates.command import CommandTestsGate

    checks_dir = tmp_path / ".issuesmith"
    checks_dir.mkdir()
    (checks_dir / "checks.yaml").write_text(
        yaml.safe_dump({"test": {"command": ["true"]}}),
        encoding="utf-8",
    )
    gate = WORKTREE_GATES["tests"](tmp_path, [], "develop")
    assert isinstance(gate, CommandTestsGate)
    assert gate._base == "develop"


# ---------------------------------------------------------------------------
# Unit tests for helper functions
# ---------------------------------------------------------------------------


def test_func_id_strips_parameters() -> None:
    assert _func_id("tests/t.py::test_f[a b]") == "tests/t.py::test_f"
    assert _func_id("tests/t.py::test_f[1]") == "tests/t.py::test_f"
    assert _func_id("tests/t.py::test_f") == "tests/t.py::test_f"


def test_parse_failed_ids_deduplicates() -> None:
    output = (
        "FAILED tests/t.py::test_a - err\n"
        "FAILED tests/t.py::test_a - err\n"
        "ERROR tests/t.py::test_b\n"
    )
    ids = _parse_failed_ids(output)
    assert ids == ["tests/t.py::test_a", "tests/t.py::test_b"]


def test_parse_failed_ids_ignores_non_failed_lines() -> None:
    output = "PASSED tests/t.py::test_x\nfailed (exit code 1)\n"
    assert _parse_failed_ids(output) == []


def _judge_new_failures(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    test_ids: list[str],
    rerun_results: list[tuple[int, str]],
    *,
    flaky_reruns: int = 2,
) -> list:
    """Call ``_judge`` with mocked baseline (all new) and controlled reruns."""
    cfg = SimpleNamespace(
        tests=SimpleNamespace(flaky_reruns=flaky_reruns),
        derived_allow=SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(
        "issuesmith.config.get_config",
        lambda: cfg,
    )
    monkeypatch.setattr(wt, "_baseline_failed_func_ids", lambda *a, **k: set())

    call_idx = 0

    def fake_run(_root: Path, args: list[str]) -> tuple[int, str]:
        nonlocal call_idx
        if call_idx < len(rerun_results):
            result = rerun_results[call_idx]
            call_idx += 1
            return result
        return 1, "\n".join(f"FAILED {a} - err" for a in args)

    monkeypatch.setattr(wt, "_run_pytest_rerun", fake_run)
    output = "\n".join(f"FAILED {tid} - AssertionError" for tid in test_ids)
    return TestsGate(root, base_branch="main")._judge(1, output)


def test_flaky_rerun_passes_recorded_as_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intermittent failure that passes on rerun -> tests.flaky (warn, non-blocking)."""
    test_id = "tests/test_flaky.py::test_flaky"
    violations = _judge_new_failures(
        monkeypatch, tmp_path, [test_id], [(0, "")],
    )

    assert len(violations) == 1
    assert violations[0].rule_id == "tests.flaky"
    assert violations[0].severity == "warn"
    assert test_id in violations[0].message




@pytest.mark.parametrize("rerun_result", [
    (124, "pytest timed out after 1500 s\n"),
    (2, "ERROR tests/test_bad.py - ImportError\n"),
    (1, "no parsable failure lines\n"),
])
def test_flaky_rerun_inconclusive_stays_pytest_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rerun_result: tuple[int, str],
) -> None:
    """A rerun without a pass verdict (timeout, collection error) must not whitewash failures."""
    test_id = "tests/test_bad.py::test_bad"
    violations = _judge_new_failures(
        monkeypatch, tmp_path, [test_id], [rerun_result, rerun_result],
    )

    assert [v.rule_id for v in violations] == ["tests.pytest_failure"]


def test_flaky_reruns_zero_skips_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flaky_reruns=0 -> no rerun; single failure is pytest_failure."""
    test_id = "tests/test_one.py::test_one"
    rerun_calls: list[list[str]] = []

    def spy_run(_root: Path, args: list[str]) -> tuple[int, str]:
        rerun_calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(wt, "_run_pytest_rerun", spy_run)
    violations = _judge_new_failures(
        monkeypatch, tmp_path, [test_id], [], flaky_reruns=0,
    )

    assert rerun_calls == []
    assert len(violations) == 1
    assert violations[0].rule_id == "tests.pytest_failure"


def test_tests_flaky_reruns_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert load_config().tests.flaky_reruns == 2


def test_tests_flaky_reruns_zero_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "tests": {"flaky_reruns": 0}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert load_config().tests.flaky_reruns == 0


def test_tests_flaky_reruns_unknown_key_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "tests": {"flaky_reruns": 2, "extra": True},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="extra"):
        load_config()


