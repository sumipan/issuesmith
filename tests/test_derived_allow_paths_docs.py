"""Derived allow_paths guard for docs (#7125)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from issuesmith.gates.worktree import check_derived_test_guard


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=False,
    )


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")


def _commit_all(root: Path, message: str = "update") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-m", message)


def _make_repo(tmp_path: Path, base_files: dict[str, str]) -> Path:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-b", "main", str(seed)], capture_output=True, check=True)
    _git(seed, "config", "user.email", "t@t.com")
    _git(seed, "config", "user.name", "T")
    _write(seed, {"conftest.py": "", **base_files})
    _commit_all(seed, "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)], capture_output=True, check=True
    )
    subprocess.run(["git", "clone", str(origin), str(clone)], capture_output=True, check=True)
    _git(clone, "config", "user.email", "t@t.com")
    _git(clone, "config", "user.name", "T")
    _git(clone, "checkout", "-b", "feat")
    return clone


_DOCS_TEST = (
    "from pathlib import Path\n\n"
    "ROOT = Path(__file__).resolve().parents[2]\n"
    "_README = ROOT / \"README.md\"\n"
    "_GUIDE = ROOT / \"docs\" / \"GUIDE.md\"\n\n\n"
    "def test_x():\n"
    "    assert _README.is_file()\n"
    "    assert _GUIDE.is_file()\n"
)


def test_guard_skips_derived_markdown(tmp_path: Path) -> None:
    """#7125: derived .md files are not subject to derived test-shape guard."""
    clone = _make_repo(tmp_path, {
        "README.md": "# readme\n",
        "tests/conventions/test_docs.py": _DOCS_TEST,
    })
    _write(clone, {"README.md": "# readme\nextra line\n"})
    _commit_all(clone, "edit readme")
    assert check_derived_test_guard(clone, "main", ["README.md"]) == []
