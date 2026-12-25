"""Tests for ``apply_bump``, ``changelog_entries``, ``fold_unreleased`` and the changelog path of ``run_bump``."""

import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from issuesmith.ops.version_bump import (
    apply_bump,
    changelog_entries,
    fold_unreleased,
    run_bump,
)

TODAY = date(2031, 2, 3)

PYPROJECT = """\
[project]
name = "demo"
version = "3.14.7"

[tool.other]
version = "9.9.9"
"""


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def commit(repo: Path, message: str, files: dict[str, str] | None = None) -> None:
    for rel, text in (files or {}).items():
        (repo / rel).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


def make_repo(tmp_path: Path, changelog: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    commit(repo, "chore: initial", {"pyproject.toml": PYPROJECT, "CHANGELOG.md": changelog})
    return repo, git(repo, "rev-parse", "HEAD")


# --- apply_bump -------------------------------------------------------------


def test_apply_bump_minor():
    new, old, ver = apply_bump(PYPROJECT, "Y")
    assert (old, ver) == ("3.14.7", "3.15.0")
    assert new == PYPROJECT.replace('version = "3.14.7"', 'version = "3.15.0"')


def test_apply_bump_patch_keeps_other_lines():
    new, old, ver = apply_bump(PYPROJECT, "Z")
    assert (old, ver) == ("3.14.7", "3.14.8")
    assert new == PYPROJECT.replace('version = "3.14.7"', 'version = "3.14.8"')
    assert 'version = "9.9.9"' in new


def test_apply_bump_without_version_line():
    assert apply_bump('[project]\nname = "demo"\n', "Z") is None


def test_apply_bump_too_few_parts():
    assert apply_bump('version = "3.14"\n', "Z") is None


def test_apply_bump_non_numeric_patch():
    assert apply_bump('version = "3.14.dev"\n', "Z") is None


def test_apply_bump_strips_suffix():
    new, old, ver = apply_bump('version = "3.14.7rc1"\n', "Z")
    assert (old, ver) == ("3.14.7rc1", "3.14.8")
    assert new == 'version = "3.14.8"\n'


# --- changelog_entries ------------------------------------------------------


def test_entries_mapping_and_order():
    got = changelog_entries(["fix: a", "refactor: b", "feat: c", "docs: d"])
    assert got == {"Added": ["c"], "Changed": ["b", "d"], "Fixed": ["a"]}
    assert list(got) == ["Added", "Changed", "Fixed"]


def test_entries_skip_types():
    assert changelog_entries(["test: a", "ci: b", "style: c", "wip: d"]) == {}


def test_entries_scope_and_breaking():
    got = changelog_entries(["feat(api)!: drop v1", "fix!: hard", "fix(db): lock"])
    assert got == {
        "Added": ["**Breaking:** api: drop v1"],
        "Fixed": ["**Breaking:** hard", "db: lock"],
    }


def test_entries_non_cc_goes_to_changed():
    assert changelog_entries(["Update stuff"]) == {"Changed": ["Update stuff"]}


def test_entries_duplicates_collapse():
    assert changelog_entries(["feat: same", "feat: same"]) == {"Added": ["same"]}


def test_entries_empty():
    assert changelog_entries([]) == {}


# --- fold_unreleased --------------------------------------------------------

PLAIN = "# Changelog\n\n## Unreleased\n\n- pending item\n\n## 1.0.0 - 2030-01-01\n\n- old\n"


def test_fold_heading_directly_below_unreleased():
    out = fold_unreleased(PLAIN, "3.15.0", TODAY)
    lines = out.splitlines()
    i = lines.index("## Unreleased")
    assert lines[i + 1] == ""
    assert lines[i + 2] == "## 3.15.0 - 2031-02-03"
    assert lines[i + 3 :][:3] == ["", "- pending item", ""]
    assert lines.index("## 1.0.0 - 2030-01-01") > i + 2


def test_fold_bracketed_unreleased():
    out = fold_unreleased(PLAIN.replace("## Unreleased", "## [Unreleased]"), "3.15.0", TODAY)
    lines = out.splitlines()
    i = lines.index("## [Unreleased]")
    assert lines[i + 2] == "## 3.15.0 - 2031-02-03"


def test_fold_copies_v_prefix_without_date():
    text = "## Unreleased\n\n- x\n\n## v1.0.0\n\n- old\n"
    out = fold_unreleased(text, "3.15.0", TODAY)
    assert "## v3.15.0\n" in out
    assert "2031" not in out


def test_fold_copies_v_prefix_with_date():
    text = "## Unreleased\n\n- x\n\n## v1.0.0 - 2030-01-01\n"
    assert "## v3.15.0 - 2031-02-03\n" in fold_unreleased(text, "3.15.0", TODAY)


def test_fold_merges_into_existing_section():
    text = "## Unreleased\n\n### Fixed\n\n- old fix\n\n### Added\n\n- thing\n"
    out = fold_unreleased(text, "3.15.0", TODAY, entries={"Fixed": ["new fix"]})
    lines = out.splitlines()
    assert lines.index("- old fix") + 1 == lines.index("- new fix")
    assert lines.index("- new fix") < lines.index("### Added")
    assert out.count("### Fixed") == 1


def test_fold_creates_missing_section():
    out = fold_unreleased(PLAIN, "3.15.0", TODAY, entries={"Fixed": ["new fix"]})
    assert "### Fixed\n\n- new fix\n" in out
    assert out.index("- new fix") < out.index("## 1.0.0")


def test_fold_entries_into_empty_unreleased():
    out = fold_unreleased("## Unreleased\n\n## 1.0.0\n", "3.15.0", TODAY, entries={"Added": ["x"]})
    assert "## 3.15.0\n" in out
    assert "### Added\n\n- x\n" in out


def test_fold_skips_entry_already_present():
    text = "## Unreleased\n\n### Fixed\n\n- Already   Here\n"
    out = fold_unreleased(text, "3.15.0", TODAY, entries={"Fixed": ["already here"]})
    assert "- already here" not in out
    assert out.count("Already   Here") == 1


def test_fold_only_duplicates_still_folds_body():
    text = "## Unreleased\n\n- Same thing\n"
    out = fold_unreleased(text, "3.15.0", TODAY, entries={"Changed": ["same thing"]})
    assert "## 3.15.0" in out
    assert out.casefold().count("same thing") == 1


def test_fold_without_unreleased_heading():
    assert fold_unreleased("# Changelog\n\n## 1.0.0\n", "3.15.0", TODAY) is None


def test_fold_empty_body_without_entries():
    assert fold_unreleased("## Unreleased\n\n## 1.0.0\n", "3.15.0", TODAY) is None


def test_fold_empty_body_with_only_duplicate_entries():
    text = "## Unreleased\n\n"
    assert fold_unreleased(text, "3.15.0", TODAY, entries={"Added": []}) is None


# --- run_bump with CHANGELOG.md ---------------------------------------------


def test_run_bump_folds_changelog(tmp_path, capsys):
    repo, base = make_repo(tmp_path, "# Changelog\n\n## Unreleased\n\n## 1.0.0 - 2030-01-01\n")
    commit(repo, "feat: shiny thing")
    commit(repo, "fix(core): crash")
    assert run_bump(repo, base) == 0
    out = capsys.readouterr().out
    assert "CHANGELOG_FOLDED: 3.14.8" in out
    changed = git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(changed) == ["CHANGELOG.md", "pyproject.toml"]
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## 3.14.8 - " in text
    assert "- shiny thing" in text
    assert "- core: crash" in text
    assert git(repo, "status", "--porcelain") == ""


def test_run_bump_leaves_changelog_without_unreleased(tmp_path, capsys):
    changelog = "# Changelog\n\n## 1.0.0\n"
    repo, base = make_repo(tmp_path, changelog)
    commit(repo, "feat: thing")
    assert run_bump(repo, base) == 0
    assert "CHANGELOG_FOLDED" not in capsys.readouterr().out
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == changelog


def test_run_bump_reports_cjk_subject(tmp_path, capsys):
    repo, base = make_repo(tmp_path, "# Changelog\n\n## Unreleased\n\n## 1.0.0\n")
    cjk = "feat: \u65e5\u672c\u8a9e\u306e\u6a5f\u80fd"
    commit(repo, cjk)
    commit(repo, "fix: plain")
    assert run_bump(repo, base) == 0
    out = capsys.readouterr().out
    assert f"CHANGELOG_SKIPPED_SUBJECT: {cjk}" in out
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "\u65e5\u672c\u8a9e" not in text
    assert "- plain" in text


def test_run_bump_keeps_cjk_subject_when_changelog_has_cjk(tmp_path, capsys):
    repo, base = make_repo(
        tmp_path, "# Changelog\n\n## Unreleased\n\n\u5909\u66f4\u306a\u3057\n\n## 1.0.0\n"
    )
    cjk = "feat: \u65e5\u672c\u8a9e"
    commit(repo, cjk)
    assert run_bump(repo, base) == 0
    assert "CHANGELOG_SKIPPED_SUBJECT" not in capsys.readouterr().out
    assert "\u65e5\u672c\u8a9e" in (repo / "CHANGELOG.md").read_text(encoding="utf-8")
