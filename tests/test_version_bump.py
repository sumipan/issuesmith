"""version_bump bump decisions: breaking commits and export surface (#4508, #8479)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.ops.version_bump import _all_names, decide_bump, run_bump

_STALE_BUMP_SUBJECT = (
    "chore: bump version to 0.2.0 (Y: B1 — commit message indicates breaking change)"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _commit(repo: Path, rel: str, content: str, message: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "commit.gpgsign", "false")
    _commit(
        repo,
        "pyproject.toml",
        '[project]\nversion = "0.1.0"\n',
        "chore: init",
    )
    _commit(repo, "src/pkg/mod.py", "def api():\n    return 1\n", "feat: add api")
    return repo


def _point_origin_main_at_head(repo: Path) -> None:
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


_MOD_WITH_EXPORTS = """\
__all__ = ["api", "other"]

def api(x=1):
    return x

def other():
    return 0

def _hidden():
    return -1
"""


def test_bump_commit_subject_alone_is_not_b1(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _point_origin_main_at_head(repo)
    _commit(repo, "pyproject.toml", 'version = "0.2.0"\n', _STALE_BUMP_SUBJECT)
    _commit(repo, "src/pkg/mod.py", "def api():\n    return 3\n", "fix: tweak internals")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


@pytest.mark.parametrize(
    "message",
    [
        "feat!: add feature",
        "fix!: handle edge case",
        "chore(scope)!: rename internal key",
        "fix: drop old API\n\nBREAKING CHANGE: drop old API",
        "fix: remove flag\n\nBREAKING-CHANGE: remove flag",
    ],
)
def test_conventional_commits_breaking_markers_are_b1(tmp_path: Path, message: str):
    repo = _init_repo(tmp_path)
    _point_origin_main_at_head(repo)
    _commit(repo, "src/pkg/mod.py", "def api():\n    return 3\n", message)

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "B1")


_README_WITH_RELEASE = """# pkg

Status: `v0.1.0`, current release `0.1.0`.

`pyproject.toml` has version = "0.1.0".
"""


def test_run_bump_leaves_readme_untouched(tmp_path: Path, capsys):
    """Refs #8016 — version bump must not read, modify, or commit README.md."""
    repo = _init_repo(tmp_path)
    _commit(repo, "README.md", _README_WITH_RELEASE, "docs: readme")
    readme_before = (repo / "README.md").read_bytes()
    _point_origin_main_at_head(repo)
    _commit(repo, "src/pkg/mod.py", "def api():\n    return 3\n", "fix: tweak internals")

    assert run_bump(repo, "origin/main") == 0

    assert (repo / "README.md").read_bytes() == readme_before
    files = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split()
    assert files == ["pyproject.toml"]
    out = capsys.readouterr().out
    assert not any("README" in line for line in out.splitlines()), out


def test_removed_internal_def_is_z(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(repo, "src/pkg/mod.py", _MOD_WITH_EXPORTS, "feat: exports")
    _point_origin_main_at_head(repo)
    after = _MOD_WITH_EXPORTS.replace("def _hidden():\n    return -1\n", "")
    _commit(repo, "src/pkg/mod.py", after, "refactor: drop helper")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


@pytest.mark.parametrize(
    ("before", "after", "label"),
    [
        (
            '__all__ = ["api"]\n\ndef api():\n    pass\n',
            '__all__ = []\n\ndef api():\n    pass\n',
            "one_line_all",
        ),
        (
            "__all__ = [\n    \"api\",\n    \"other\",\n]\n\ndef api():\n    pass\n\ndef other():\n    pass\n",
            "__all__ = [\n    \"api\",\n]\n\ndef api():\n    pass\n\ndef other():\n    pass\n",
            "multiline_all",
        ),
        (
            '__all__: list[str] = ["api"]\n\ndef api():\n    pass\n',
            '__all__: list[str] = []\n\ndef api():\n    pass\n',
            "annotated_all",
        ),
        (
            '__all__ = ["api"]\n\ndef api():\n    pass\n',
            None,
            "file_deleted",
        ),
    ],
    ids=["one_line_all", "multiline_all", "annotated_all", "file_deleted"],
)
def test_removed_export_is_y(tmp_path: Path, before: str, after: str | None, label: str):
    repo = _init_repo(tmp_path)
    _commit(repo, "src/pkg/exports.py", before, "feat: exports")
    _point_origin_main_at_head(repo)
    if after is None:
        (repo / "src/pkg/exports.py").unlink()
        _git(repo, "add", "src/pkg/exports.py")
        _git(repo, "commit", "-q", "-m", "refactor: remove module")
    else:
        _commit(repo, "src/pkg/exports.py", after, "refactor: trim exports")

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "B2"), decision.reason


def test_add_and_remove_export_is_y(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["api"]\n\ndef api():\n    pass\n',
        "feat: exports",
    )
    _point_origin_main_at_head(repo)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["new_fn"]\n\ndef api():\n    pass\n\ndef new_fn():\n    pass\n',
        "feat: swap export",
    )

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "A2"), decision.reason


def test_moved_module_with_all_is_a2(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["api"]\n\ndef api():\n    pass\n',
        "feat: exports",
    )
    _point_origin_main_at_head(repo)
    _git(repo, "mv", "src/pkg/exports.py", "src/pkg/moved.py")
    _git(repo, "commit", "-q", "-m", "refactor: move module")

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "A2"), decision.reason


def test_all_loss_precedes_incompatible_signature(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["api", "old"]\n\ndef api(value=1):\n    pass\n\ndef old():\n    pass\n',
        "feat: exports",
    )
    _point_origin_main_at_head(repo)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["api"]\n\ndef api(value):\n    pass\n\ndef old():\n    pass\n',
        "refactor: change exports",
    )

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "B2"), decision.reason


def test_entry_point_addition_is_z(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "src/pkg/exports.py",
        '__all__ = ["api"]\n\ndef api():\n    pass\n',
        "feat: exports",
    )
    _commit(
        repo,
        "pyproject.toml",
        '[project]\nversion = "0.1.0"\n\n[project.scripts]\nold = "pkg:main"\n',
        "chore: scripts",
    )
    _point_origin_main_at_head(repo)
    body = (
        '[project]\nversion = "0.1.0"\n\n'
        '[project.scripts]\n'
        'old = "pkg:main"\n'
        'new = "pkg:other"\n'
    )
    _commit(repo, "pyproject.toml", body, "feat: new script")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


@pytest.mark.parametrize(
    ("before_sig", "after_sig", "expect_y"),
    [
        ("def api(a, b=1):", "def api(a, b=1, c=2):", False),
        ("def api(a, *, b=1):", "def api(a, *, b=1, c=2):", False),
        ("def api(a):", "def api(a, **kwargs):", False),
        ("def api(a):", "def api(a, b):", True),
        ("def api(a):", "def api(a, *, b):", True),
        ("def api(a, *, b=1):", "def api(a, *, b):", True),
        ("def api(a, b=1):", "def api(a, c=1, b=1):", True),
        ("def api(a, b):", "def api(a):", True),
        ("def api(a):", "def api(b):", True),
        ("def api(a, b):", "def api(b, a):", True),
        ("def api(a, b=1):", "def api(a, b):", True),
    ],
)
def test_signature_compatibility(
    tmp_path: Path, before_sig: str, after_sig: str, expect_y: bool
):
    repo = _init_repo(tmp_path)
    before = f'__all__ = ["api"]\n\n{before_sig}\n    pass\n'
    after = f'__all__ = ["api"]\n\n{after_sig}\n    pass\n'
    _commit(repo, "src/pkg/sig.py", before, "feat: api")
    _point_origin_main_at_head(repo)
    _commit(repo, "src/pkg/sig.py", after, "refactor: api sig")

    decision = decide_bump(repo, "origin/main")

    if expect_y:
        assert (decision.bump_type, decision.reason_code) == ("Y", "B3"), decision.reason
    else:
        assert decision.bump_type == "Z", decision.reason


def test_unreadable_file_does_not_hide_removed_export(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "src/pkg/good.py",
        '__all__ = ["api"]\n\ndef api():\n    pass\n',
        "feat: good",
    )
    _commit(
        repo,
        "src/pkg/bad.py",
        '__all__ = ["x"]\n\ndef x():\n    pass\n',
        "feat: bad",
    )
    _point_origin_main_at_head(repo)
    _commit(
        repo,
        "src/pkg/good.py",
        '__all__ = []\n\ndef api():\n    pass\n',
        "refactor: drop export",
    )
    _commit(
        repo,
        "src/pkg/bad.py",
        "def oops(:\n    pass\n",
        "refactor: break syntax",
    )

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "B2"), decision.reason
    assert "api" in decision.reason


@pytest.mark.parametrize(
    "after",
    ["def oops(:\n    pass\n", "__all__ = list(globals())\n"],
    ids=["syntax_error", "non_literal_all"],
)
def test_unreadable_head_alone_is_z(tmp_path: Path, after: str):
    repo = _init_repo(tmp_path)
    _commit(repo, "src/pkg/bad.py", '__all__ = ["x"]\n\ndef x():\n    pass\n', "feat: bad")
    _point_origin_main_at_head(repo)
    _commit(repo, "src/pkg/bad.py", after, "refactor: unreadable")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


def test_entry_point_removed_and_breaking_subject_are_y(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "pyproject.toml",
        '[project]\nversion = "0.1.0"\n\n[project.scripts]\nrun = "pkg:main"\n',
        "chore: scripts",
    )
    _point_origin_main_at_head(repo)
    body = '[project]\nversion = "0.1.0"\n\n[project.scripts]\n'
    _commit(repo, "pyproject.toml", body, "refactor: drop script")
    decision_b4 = decide_bump(repo, "origin/main")
    assert (decision_b4.bump_type, decision_b4.reason_code) == ("Y", "B4"), decision_b4.reason

    (tmp_path / "repo2").mkdir()
    repo2 = _init_repo(tmp_path / "repo2")
    _point_origin_main_at_head(repo2)
    _commit(repo2, "src/pkg/mod.py", "def api():\n    return 3\n", "feat!: breaking")

    decision_b1 = decide_bump(repo2, "origin/main")
    assert (decision_b1.bump_type, decision_b1.reason_code) == ("Y", "B1")


_MULTILINE_ALL_BEFORE = """\
__all__ = [
    "alpha",
    "beta",
]

from somewhere import alpha, beta
"""


def test_multiline_all_gain_is_a2(tmp_path: Path):
    """Refs #8469."""
    repo = _init_repo(tmp_path)
    _commit(repo, "src/pkg/reexport.py", _MULTILINE_ALL_BEFORE, "feat: reexports")
    _point_origin_main_at_head(repo)
    after = _MULTILINE_ALL_BEFORE.replace(
        '"beta",\n]', '"beta",\n    "gamma",\n]'
    ).replace(
        "from somewhere import alpha, beta",
        "from somewhere import alpha, beta, gamma",
    )
    _commit(repo, "src/pkg/reexport.py", after, "feat: export gamma")

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "A2"), decision.reason
    assert "gamma" in decision.reason


def test_multiline_all_loss_is_b2(tmp_path: Path):
    """Refs #8469."""
    repo = _init_repo(tmp_path)
    _commit(repo, "src/pkg/reexport.py", _MULTILINE_ALL_BEFORE, "feat: reexports")
    _point_origin_main_at_head(repo)
    after = _MULTILINE_ALL_BEFORE.replace('"beta",\n]', "]")
    _commit(repo, "src/pkg/reexport.py", after, "refactor: drop beta export")

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "B2"), decision.reason
    assert "__all__ lost" in decision.reason
    assert "beta" in decision.reason


def test_all_reorder_only_is_z(tmp_path: Path):
    """Refs #8469."""
    repo = _init_repo(tmp_path)
    before = """\
__all__ = [
    "alpha",
    "beta",
]
"""
    _commit(repo, "src/pkg/order.py", before, "feat: exports")
    _point_origin_main_at_head(repo)
    after = """\
__all__ = [
    "beta",
    "alpha",
]
"""
    _commit(repo, "src/pkg/order.py", after, "style: reorder __all__")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


def test_new_module_with_all_is_a2(tmp_path: Path):
    """Refs #8469."""
    repo = _init_repo(tmp_path)
    _point_origin_main_at_head(repo)
    body = """\
from pkg.inner import helper

__all__ = ["helper"]
"""
    _commit(repo, "src/pkg/sub/__init__.py", body, "feat: subpackage reexport")

    decision = decide_bump(repo, "origin/main")

    assert (decision.bump_type, decision.reason_code) == ("Y", "A2"), decision.reason
    assert "helper" in decision.reason


def test_non_literal_all_change_is_z(tmp_path: Path):
    """Refs #8469."""
    repo = _init_repo(tmp_path)
    before = """\
_BASE = ["alpha"]

__all__ = _BASE + ["beta"]

def alpha():
    pass

def beta():
    pass
"""
    _commit(repo, "src/pkg/dynamic.py", before, "feat: dynamic all")
    _point_origin_main_at_head(repo)
    after = before.replace('_BASE + ["beta"]', '_BASE + ["beta", "gamma"]')
    _commit(repo, "src/pkg/dynamic.py", after, "feat: extend all")

    decision = decide_bump(repo, "origin/main")

    assert decision.bump_type == "Z", decision.reason


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('__all__ = ["a", "b"]\n', {"a", "b"}),
        ('__all__ = ("a", "b")\n', {"a", "b"}),
        ("def x():\n    pass\n", None),
        ("def oops(:\n    pass\n", None),
        ('__all__ = ["a"]\n__all__ += ["b"]\n', None),
        ('__all__ = other = ["a"]\n', None),
    ],
    ids=["list", "tuple", "no_all", "syntax_error", "augmented", "multi_target"],
)
def test_all_names(source: str, expected: set[str] | None):
    """Refs #8469."""
    assert _all_names(source) == expected
