"""Tests for the derived-test guard, allow-path derivation, PublishDiffGate and lint/tests builders."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.gates.worktree import (
    WORKTREE_GATES,
    PublishDiffGate,
    check_derived_test_guard,
    derive_static_ledger_allow_paths,
    derive_static_test_allow_paths,
)
from issuesmith.target_checks import SkippedGate

LEDGER_GLOB = "tests/conventions/known_*.txt"

BASE_TESTS = (
    "import pytest\n\n"
    "def test_one():\n    assert 1 == 1\n    assert 2 == 2\n\n"
    "def test_two():\n    assert 3 == 3\n"
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _write(repo: Path, name: str, content: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _commit(repo: Path, name: str, content: str, msg: str) -> None:
    _write(repo, name, content)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg)


def _clone(origin: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    _git(dest, "config", "user.email", "t@example.com")
    _git(dest, "config", "user.name", "t")
    _git(dest, "config", "commit.gpgsign", "false")
    return dest


def _make_repos(tmp_path: Path, files: dict[str, str]) -> Path:
    """Create origin with ``files`` on main and return a worktree clone on a work branch."""
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    seed = _clone(origin, tmp_path / "seed")
    _git(seed, "checkout", "-q", "-B", "main")
    _commit(seed, "README.txt", "readme\n", "init")
    for name, content in files.items():
        _write(seed, name, content)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "files")
    _git(seed, "push", "-q", "origin", "main")
    wt = _clone(origin, tmp_path / "wt")
    _git(wt, "checkout", "-q", "-b", "work")
    return wt


def _rules(violations) -> list[str]:
    return [v.rule_id for v in violations]


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    return _make_repos(
        tmp_path,
        {
            "tests/test_a.py": BASE_TESTS,
            "tests/conventions/known_x.txt": "alpha\nbeta\n",
        },
    )


def _guard(wt: Path, path: str = "tests/test_a.py", **kw):
    return check_derived_test_guard(wt, "main", [path], **kw)


def test_removed_test_is_weakened(wt: Path) -> None:
    _write(wt, "tests/test_a.py", "def test_one():\n    assert 1 == 1\n    assert 2 == 2\n    assert 3\n")
    violations = _guard(wt)
    assert _rules(violations) == ["derived_allow.test_weakened"]
    assert "test_two" in violations[0].message
    assert violations[0].location == "tests/test_a.py"


def test_fewer_asserts_is_weakened(wt: Path) -> None:
    _write(wt, "tests/test_a.py", "def test_one():\n    assert 1 == 1\n\ndef test_two():\n    assert 3\n")
    assert _rules(_guard(wt)) == ["derived_allow.test_weakened"]


def test_added_skip_is_reported(wt: Path) -> None:
    _write(wt, "tests/test_a.py", BASE_TESTS + "\n@pytest.mark.skip\ndef test_three():\n    assert 1\n")
    assert _rules(_guard(wt)) == ["derived_allow.test_skipped"]


def test_added_xfail_is_reported(wt: Path) -> None:
    _write(wt, "tests/test_a.py", BASE_TESTS.replace("def test_two", "@pytest.mark.xfail\ndef test_two"))
    assert _rules(_guard(wt)) == ["derived_allow.test_skipped"]


def test_unchanged_file_is_clean(wt: Path) -> None:
    assert _guard(wt) == []


def test_additional_test_is_clean(wt: Path) -> None:
    _write(wt, "tests/test_a.py", BASE_TESTS + "\ndef test_three():\n    assert 4 == 4\n")
    assert _guard(wt) == []


def test_unparsable_file_is_weakened(wt: Path) -> None:
    _write(wt, "tests/test_a.py", "def test_one(:\n")
    assert _rules(_guard(wt)) == ["derived_allow.test_weakened"]


def test_missing_file_is_weakened(wt: Path) -> None:
    (wt / "tests/test_a.py").unlink()
    assert _rules(_guard(wt)) == ["derived_allow.test_weakened"]


def test_new_file_not_on_base_is_clean(wt: Path) -> None:
    _write(wt, "tests/test_new.py", "def test_n():\n    assert 1\n")
    assert _guard(wt, "tests/test_new.py") == []


def test_unparsable_base_file_is_skipped(tmp_path: Path) -> None:
    wt = _make_repos(tmp_path, {"tests/test_b.py": "def broken(:\n"})
    _write(wt, "tests/test_b.py", "def test_b():\n    assert 1\n")
    assert _guard(wt, "tests/test_b.py") == []


def test_markdown_path_is_skipped(wt: Path) -> None:
    _write(wt, "notes.md", "not python (\n")
    assert _guard(wt, "notes.md") == []


def test_ledger_gaining_a_line_is_reported(wt: Path) -> None:
    _write(wt, "tests/conventions/known_x.txt", "alpha\nbeta\ngamma\n")
    violations = _guard(wt, "tests/conventions/known_x.txt", ledger_globs=(LEDGER_GLOB,))
    assert _rules(violations) == ["derived_allow.ledger_grew"]
    assert "gamma" in violations[0].message
    assert "alpha" not in violations[0].message


def test_ledger_losing_a_line_is_clean(wt: Path) -> None:
    _write(wt, "tests/conventions/known_x.txt", "alpha\n")
    assert _guard(wt, "tests/conventions/known_x.txt", ledger_globs=(LEDGER_GLOB,)) == []


def test_removed_ledger_is_clean(wt: Path) -> None:
    (wt / "tests/conventions/known_x.txt").unlink()
    assert _guard(wt, "tests/conventions/known_x.txt", ledger_globs=(LEDGER_GLOB,)) == []


def test_ledger_not_on_base_is_clean(wt: Path) -> None:
    _write(wt, "tests/conventions/known_new.txt", "one\n")
    assert _guard(wt, "tests/conventions/known_new.txt", ledger_globs=(LEDGER_GLOB,)) == []


def test_ledger_path_without_globs_is_parsed_as_python(wt: Path) -> None:
    _write(wt, "tests/conventions/known_x.txt", "alpha\nbeta\ngamma (\n")
    assert _rules(_guard(wt, "tests/conventions/known_x.txt")) == ["derived_allow.test_weakened"]


@pytest.fixture
def derive_wt(tmp_path: Path) -> Path:
    return _make_repos(
        tmp_path,
        {
            "src/pkg/widget.py": "def old_helper():\n    return 1\n",
            "src/pkg/user.py": "from pkg.widget import old_helper\n",
            "tests/test_dotted.py": "import pkg.widget\n",
            "tests/test_path.py": "PATH = 'src/pkg/widget.py'\n",
            "tests/test_func.py": "def test_f():\n    frobnicate()\n",
            "tests/test_enum.py": "GLOB = 'tests/enum'\n",
            "tests/test_other.py": "def test_o():\n    assert True\n",
            "tests/test_importer.py": "# covers src/pkg/user.py\n",
            "tests/conventions/known_a.txt": "x\n",
            "docs/widget.md": "pkg.widget\n",
        },
    )


def _change_widget(wt: Path) -> list[str]:
    _commit(
        wt,
        "src/pkg/widget.py",
        "def old_helper():\n    return 1\n\ndef frobnicate():\n    return 2\n",
        "change widget",
    )
    return ["src/pkg/widget.py"]


def _derive(wt: Path, candidates: list[str], allow: list[str] | None = None) -> list[str]:
    return derive_static_test_allow_paths(
        wt, "main", candidates, _change_widget(wt), allow or []
    )


def test_derive_returns_tests_naming_changed_module(derive_wt: Path) -> None:
    got = _derive(
        derive_wt,
        ["tests/test_dotted.py", "tests/test_path.py", "tests/test_func.py", "tests/test_other.py"],
    )
    assert got == ["tests/test_dotted.py", "tests/test_func.py", "tests/test_path.py"]


def test_derive_follows_direct_importer_paths(derive_wt: Path) -> None:
    assert _derive(derive_wt, ["tests/test_importer.py", "tests/test_other.py"]) == [
        "tests/test_importer.py"
    ]


def test_derive_excludes_non_tests_allowed_and_missing_candidates(derive_wt: Path) -> None:
    _write(derive_wt, "tests/test_new.py", "import pkg.widget\n")
    got = _derive(
        derive_wt,
        ["docs/widget.md", "tests/test_dotted.py", "tests/test_path.py", "tests/test_new.py"],
        allow=["tests/test_dotted.py"],
    )
    assert got == ["tests/test_path.py"]


def test_derive_with_no_candidates_is_empty(derive_wt: Path) -> None:
    assert _derive(derive_wt, []) == []


def test_derive_detects_untracked_structural_change(derive_wt: Path) -> None:
    _write(derive_wt, "tests/enum/new_case.py", "x = 1\n")
    got = derive_static_test_allow_paths(
        derive_wt, "main", ["tests/test_enum.py"], ["tests/enum/new_case.py"], []
    )
    assert got == ["tests/test_enum.py"]


def test_ledger_derivation_filters_candidates(derive_wt: Path) -> None:
    _write(derive_wt, "tests/conventions/known_new.txt", "n\n")
    candidates = [
        "tests/conventions/known_a.txt",
        "tests/conventions/known_new.txt",
        "tests/test_other.py",
    ]
    got = derive_static_ledger_allow_paths(derive_wt, "main", candidates, [], [LEDGER_GLOB])
    assert got == ["tests/conventions/known_a.txt"]
    allowed = derive_static_ledger_allow_paths(
        derive_wt, "main", candidates, ["tests/conventions/known_a.txt"], [LEDGER_GLOB]
    )
    assert allowed == []
    assert derive_static_ledger_allow_paths(derive_wt, "main", candidates, [], []) == []


def test_publish_diff_gate_runs_on_committed_and_untracked_changes(derive_wt: Path) -> None:
    _commit(derive_wt, "own.txt", "own\n", "own")
    _write(derive_wt, "untracked.txt", "u\n")
    result = PublishDiffGate(derive_wt, "main").check("", [])
    assert isinstance(result, list)


def test_publish_diff_gate_fix_returns_input() -> None:
    sentinel = object()
    assert PublishDiffGate(Path("."), "main").fix(sentinel) is sentinel  # type: ignore[arg-type]


@pytest.mark.parametrize("gate_id", ["lint", "tests"])
def test_lint_and_tests_are_skipped_without_declaration(tmp_path: Path, gate_id: str) -> None:
    wt = _make_repos(tmp_path, {})
    gate = WORKTREE_GATES[gate_id](wt, [], "main")  # type: ignore[operator]
    assert isinstance(gate, SkippedGate)
    assert gate.check("", []) == []
