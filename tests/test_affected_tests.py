"""Tests for .issuesmith/affected_tests.py (Refs #8310)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
_AFFECTED = ROOT / ".issuesmith" / "affected_tests.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("affected_tests", _AFFECTED)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def affected_tests():
    return _load_module()


def _touch(repo: Path, rel: str, text: str = "# x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_mirror_tests_selected_for_changed_module(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #8310 AC1: src module maps to test_<mod> under tests/ only."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "src/pkg/foo.py")
    _touch(repo, "src/pkg/bar/__init__.py")
    _touch(repo, "tests/test_foo.py")
    _touch(repo, "tests/test_foo_extra.py")
    _touch(repo, "tests/test_bar.py")
    _touch(repo, "tests/test_bar_qux.py")
    _touch(repo, "tests/sub/test_other.py")
    _touch(repo, "tests/gate_rules/test_foo_gate.py")

    from_foo = affected_tests.select_tests(repo, ["src/pkg/foo.py"])
    assert from_foo == ["tests/gate_rules/test_foo_gate.py", "tests/test_foo.py", "tests/test_foo_extra.py"]

    from_init = affected_tests.select_tests(repo, ["src/pkg/bar/__init__.py"])
    assert from_init == ["tests/test_bar.py", "tests/test_bar_qux.py"]


def test_changed_test_file_selected(tmp_path: Path, affected_tests) -> None:
    """Refs #8310 AC2: changed test_*.py paths are selected when they exist."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/a/test_b.py")
    _touch(repo, "tests/a/test_c.py")

    assert affected_tests.select_tests(repo, ["tests/a/test_b.py"]) == [
        "tests/a/test_b.py"
    ]
    assert affected_tests.select_tests(repo, ["tests/a/test_missing.py"]) == []


def test_conftest_selects_tests_below_it(tmp_path: Path, affected_tests) -> None:
    """Refs #8310 AC3: conftest change selects all test_*.py under its tree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/sub/conftest.py")
    _touch(repo, "tests/sub/test_one.py")
    _touch(repo, "tests/sub/deep/test_two.py")
    _touch(repo, "tests/top/test_three.py")

    result = affected_tests.select_tests(repo, ["tests/sub/conftest.py"])

    assert result == [
        "tests/sub/deep/test_two.py",
        "tests/sub/test_one.py",
    ]


def test_no_affected_tests_writes_empty_junit(
    tmp_path: Path, affected_tests, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #8310 AC4: zero selected tests skips pytest and writes empty JUnit."""
    junit = tmp_path / "out" / "junit.xml"
    argv = ["-q", f"--junitxml={junit}"]
    run_mock = mock.MagicMock()

    monkeypatch.chdir(tmp_path)
    with mock.patch.object(affected_tests, "changed_files", return_value=[]):
        with mock.patch.object(affected_tests, "run_pytest", run_mock):
            code = affected_tests.main(argv)

    assert code == 0
    run_mock.assert_not_called()
    assert junit.is_file()
    assert 'tests="0"' in junit.read_text(encoding="utf-8")


def test_timeout_returns_124(
    tmp_path: Path, affected_tests, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #8310 AC5: run_pytest returns 124 and prints timeout message."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/test_sample.py")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=affected_tests.TIMEOUT_SECONDS)

    monkeypatch.chdir(repo)
    with mock.patch.object(affected_tests, "changed_files", return_value=["src/sample.py"]):
        with mock.patch("subprocess.run", side_effect=fake_run):
            with mock.patch("sys.stderr", new_callable=mock.MagicMock) as err:
                code = affected_tests.run_pytest(
                    ["-q", "--junitxml=ignore.xml", "tests/test_sample.py"]
                )

    assert code == 124
    err.write.assert_called()
    written = "".join(call.args[0] for call in err.write.call_args_list)
    assert "affected tests exceeded 300s" in written


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_changed_files_includes_untracked_and_excludes_deleted(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #8310 AC2: real git repo; untracked tests selected, deleted ones not."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _touch(repo, "tests/test_keep.py")
    _touch(repo, "tests/test_gone.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")

    _touch(repo, "tests/test_keep.py", "# changed\n")
    _touch(repo, "tests/test_new.py")
    (repo / "tests" / "test_gone.py").unlink()

    changed = affected_tests.changed_files(repo)
    assert changed == ["tests/test_keep.py", "tests/test_new.py"]
    assert affected_tests.select_tests(repo, changed) == [
        "tests/test_keep.py",
        "tests/test_new.py",
    ]


def test_diagnostic_json_runs_only_listed_node_ids(
    tmp_path: Path, affected_tests, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-8 — ISSUESMITH_FAILED_JUNIT_CASES selects pytest node IDs only."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/test_a.py")
    _touch(repo, "tests/test_b.py")
    run_mock = mock.MagicMock(return_value=0)

    raw = (
        '[{"id":"tests.test_a::test_a","file":"tests/test_a.py"},'
        '{"id":"tests.test_b.TestB::test_b","file":"tests/test_b.py"}]'
    )
    monkeypatch.setenv("ISSUESMITH_FAILED_JUNIT_CASES", raw)
    monkeypatch.chdir(repo)
    with mock.patch.object(affected_tests, "run_pytest", run_mock):
        code = affected_tests.main(["-q"])

    assert code == 0
    run_mock.assert_called_once()
    args = run_mock.call_args[0][0]
    assert "tests/test_a.py::test_a" in args
    assert "tests/test_b.py::TestB::test_b" in args


def test_diagnostic_json_rejects_id_from_another_file(
    tmp_path: Path, affected_tests,
) -> None:
    """AC-9 — mismatched JUnit ID/file input fails closed."""
    repo = tmp_path / "repo"
    repo.mkdir()

    raw = '[{"id":"tests.test_b::test_b","file":"tests/test_a.py"}]'

    with pytest.raises(ValueError, match="does not match file"):
        affected_tests.parse_failed_junit_cases(repo, raw)


def test_invalid_diagnostic_json_fails_without_pytest(
    tmp_path: Path, affected_tests, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-9 — bad diagnostic JSON exits non-zero and does not run all tests."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_mock = mock.MagicMock()

    monkeypatch.setenv("ISSUESMITH_FAILED_JUNIT_CASES", '{"not": "a list"}')
    monkeypatch.chdir(repo)
    with mock.patch.object(affected_tests, "run_pytest", run_mock):
        code = affected_tests.main(["-q"])

    assert code == 2
    run_mock.assert_not_called()


def test_changed_files_without_origin_main_raises(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #8310: missing origin/main makes changed_files raise RuntimeError."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    with pytest.raises(RuntimeError):
        affected_tests.changed_files(repo)


def test_conventions_added_when_src_changes(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #10490 — src/ changes include tests under tests/conventions/."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "src/pkg/foo.py")
    _touch(repo, "tests/test_foo.py")
    _touch(repo, "tests/conventions/test_x.py")

    with_foo = affected_tests.select_tests(repo, ["src/pkg/foo.py"])
    assert with_foo == [
        "tests/conventions/test_x.py",
        "tests/test_foo.py",
    ]

    only_new = affected_tests.select_tests(repo, ["src/pkg/new.py"])
    assert only_new == ["tests/conventions/test_x.py"]


def test_conventions_added_when_test_changes(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #10490 — tests/ changes include tests under tests/conventions/."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/a/test_b.py")
    _touch(repo, "tests/conventions/test_x.py")

    assert affected_tests.select_tests(repo, ["tests/a/test_b.py"]) == [
        "tests/a/test_b.py",
        "tests/conventions/test_x.py",
    ]


def test_conventions_not_added_for_docs_only(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #10490 — doc-only changes do not select convention tests."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "docs/guide.md", "# guide\n")
    _touch(repo, "README.md", "# readme\n")
    _touch(repo, "tests/conventions/test_x.py")

    assert affected_tests.select_tests(
        repo, ["docs/guide.md", "README.md"]
    ) == []


def test_no_conventions_dir_keeps_selection(
    tmp_path: Path, affected_tests
) -> None:
    """Refs #10490 — without tests/conventions/, selection is unchanged."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "src/pkg/foo.py")
    _touch(repo, "tests/test_foo.py")

    assert affected_tests.select_tests(repo, ["src/pkg/foo.py"]) == [
        "tests/test_foo.py",
    ]


def test_diagnostic_cases_skip_conventions(
    tmp_path: Path, affected_tests, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10490 — diagnostic JUnit path does not pull in convention tests."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _touch(repo, "tests/test_foo.py")
    _touch(repo, "tests/conventions/test_x.py")
    run_mock = mock.MagicMock(return_value=0)

    raw = '[{"id":"tests.test_foo::test_foo","file":"tests/test_foo.py"}]'
    monkeypatch.setenv("ISSUESMITH_FAILED_JUNIT_CASES", raw)
    monkeypatch.chdir(repo)
    with mock.patch.object(affected_tests, "run_pytest", run_mock):
        code = affected_tests.main(["-q"])

    assert code == 0
    run_mock.assert_called_once()
    args = run_mock.call_args[0][0]
    assert args.count("tests/test_foo.py::test_foo") == 1
    assert not any("tests/conventions" in arg for arg in args)
