"""Tests for the acceptance-criteria YAML contract and its repository checks."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from issuesmith.ac_contract import (
    AcContractError,
    GateMaterializationError,
    GrepError,
    dual_gate_roots,
    extract_contract_from_body,
    grep_matches,
    run_checks,
)
from issuesmith.config import get_config

pytestmark = pytest.mark.usefixtures("tmp_config")

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        [*_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return out.stdout


def make_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    write(root, files)
    return root


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def commit_all(root: Path, msg: str = "c") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)


def body(yaml_text: str, *, before: str = "", after: str = "") -> str:
    heading = get_config().sections["acceptance_criteria"]
    return f"{before}## {heading}\n\n```yaml\n{yaml_text}\n```\n{after}"


def results(records: list[dict], check: str) -> list[str]:
    return [r["result"] for r in records if r["check"] == check]


# --- behaviour 1: extract_contract_from_body ---------------------------------


def test_first_yaml_block_in_section_is_the_contract():
    heading = get_config().sections["acceptance_criteria"]
    text = (
        "## Other\n\n```yaml\nx: 1\n```\n\n"
        f"## {heading}\n\n```yaml\na: 1\n```\n\n```yaml\nb: 2\n```\n"
    )
    assert extract_contract_from_body(text) == {"a": 1}


def test_numbered_heading_is_accepted():
    heading = get_config().sections["acceptance_criteria"]
    text = f"## 7. {heading} (AC)\n```yaml\na: 1\n```\n"
    assert extract_contract_from_body(text) == {"a": 1}


def test_yaml_block_outside_section_is_ignored():
    heading = get_config().sections["acceptance_criteria"]
    text = f"## {heading}\n\nno fence\n\n## Next\n\n```yaml\na: 1\n```\n"
    assert extract_contract_from_body(text) is None


def test_missing_section_or_fence_gives_none():
    assert extract_contract_from_body("## Something\n```yaml\na: 1\n```\n") is None
    assert extract_contract_from_body(body("a: 1").replace("yaml", "text")) is None


def test_broken_yaml_raises_with_line_number():
    with pytest.raises(AcContractError, match=r"line \d+ column \d+"):
        extract_contract_from_body(body("a: [1, 2\nb: 3"))


def test_non_mapping_yaml_raises():
    with pytest.raises(AcContractError):
        extract_contract_from_body(body("- a\n- b"))


# --- behaviour 2: paths -------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/a.py", "PASS"),
        ("src/missing.py", "FAIL"),
        ("src/*.py", "PASS"),
        ("lib/*.py", "FAIL"),
    ],
)
def test_paths_must_exist(tmp_path, path, expected):
    repo = make_repo(tmp_path / "r", {"src/a.py": "x"})
    records = run_checks({"paths_must_exist": [path]}, repo)
    assert results(records, "paths_must_exist") == [expected]


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("src/missing.py", ["PASS"]),
        ("lib/*.py", ["PASS"]),
        ("src/a.py", ["FAIL"]),
        ("src/*.py", ["FAIL", "FAIL"]),
    ],
)
def test_paths_must_not_exist(tmp_path, pattern, expected):
    repo = make_repo(tmp_path / "r", {"src/a.py": "x", "src/b.py": "y"})
    records = run_checks({"paths_must_not_exist": [pattern]}, repo)
    assert results(records, "paths_must_not_exist") == expected
    if expected == ["FAIL", "FAIL"]:
        assert {r["path"] for r in records} == {"src/a.py", "src/b.py"}


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a/../b", ""])
@pytest.mark.parametrize("check", ["paths_must_exist", "paths_must_not_exist"])
def test_invalid_paths_fail(tmp_path, check, bad):
    repo = make_repo(tmp_path / "r", {"a.txt": "x"})
    records = run_checks({check: [bad]}, repo)
    assert [(r["result"], r["detail"]) for r in records] == [
        ("FAIL", records[0]["detail"])
    ]
    assert "invalid path" in records[0]["detail"]


# --- behaviour 3: greps -------------------------------------------------------


def grep_contract(**entry):
    return {"greps_must_be_empty": [entry]}


def test_grep_plain_text_and_regex_patterns_report_matched_files(tmp_path):
    repo = make_repo(tmp_path / "r", {"src/a.py": "TODO here", "src/b.py": "v12"})
    plain = run_checks(grep_contract(pattern="TODO", paths=["src"]), repo)
    regex = run_checks(grep_contract(pattern=r"v[0-9]+", paths=["src"]), repo)
    assert (plain[0]["result"], plain[0]["detail"]) == ("FAIL", "src/a.py")
    assert (regex[0]["result"], regex[0]["detail"]) == ("FAIL", "src/b.py")


def test_grep_detail_names_every_matched_file(tmp_path):
    repo = make_repo(tmp_path / "r", {"a.txt": "bad", "b.txt": "bad"})
    (rec,) = run_checks(grep_contract(pattern="bad", paths=["."]), repo)
    assert rec["detail"] == "a.txt, b.txt"


def test_grep_without_match_passes(tmp_path):
    repo = make_repo(tmp_path / "r", {"a.txt": "fine"})
    (rec,) = run_checks(grep_contract(pattern="bad", paths=["."]), repo)
    assert rec["result"] == "PASS"


def test_grep_is_limited_to_paths_and_drops_excludes(tmp_path):
    repo = make_repo(
        tmp_path / "r",
        {"src/a.py": "bad", "src/gen/b.py": "bad", "docs/c.md": "bad"},
    )
    entry = {"pattern": "bad", "paths": ["src"]}
    assert grep_matches(repo, entry) == ["src/a.py", "src/gen/b.py"]
    entry["exclude"] = ["src/gen"]
    assert grep_matches(repo, entry) == ["src/a.py"]


@pytest.mark.parametrize(
    "entry",
    [
        {"pattern": "(", "paths": ["."]},
        {"pattern": "x", "paths": []},
        {"pattern": "x", "paths": ["."], "extra": 1},
    ],
)
def test_invalid_grep_entry_fails(tmp_path, entry):
    repo = make_repo(tmp_path / "r", {"a.txt": "x"})
    (rec,) = run_checks({"greps_must_be_empty": [entry]}, repo)
    assert rec["result"] == "FAIL"
    assert rec["detail"]


def test_grep_at_ref_searches_commit_and_strips_prefix(tmp_path):
    repo = make_repo(tmp_path / "r", {"a.txt": "bad"})
    commit_all(repo)
    (repo / "a.txt").write_text("clean")
    entry = {"pattern": "bad", "paths": ["."], "exclude": []}
    assert grep_matches(repo, entry, ref="HEAD") == ["a.txt"]
    assert grep_matches(repo, entry) == []


def test_grep_git_error_raises(tmp_path):
    repo = make_repo(tmp_path / "r", {"a.txt": "bad"})
    commit_all(repo)
    entry = {"pattern": "bad", "paths": ["."], "exclude": []}
    with pytest.raises(GrepError):
        grep_matches(repo, entry, ref="no-such-ref")


# --- behaviour 4 and 7: references --------------------------------------------


def refs_repo(tmp_path, data: str):
    return make_repo(tmp_path / "r", {"conf.yaml": data, "real/file.py": "x"})


def ref(key_path: str) -> dict:
    return {"references_must_resolve": [{"file": "conf.yaml", "key_path": key_path}]}


def test_reference_file_without_key_path_checks_existence(tmp_path):
    repo = refs_repo(tmp_path, "a: 1")
    ok = run_checks({"references_must_resolve": ["conf.yaml"]}, repo)
    bad = run_checks({"references_must_resolve": ["nope.yaml"]}, repo)
    assert results(ok, "references_must_resolve") == ["PASS"]
    assert results(bad, "references_must_resolve") == ["FAIL"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [("real/file.py", "PASS"), ("real/gone.py", "FAIL")],
)
def test_reference_key_path_values_are_checked_against_repo(tmp_path, value, expected):
    repo = refs_repo(tmp_path, f"items:\n  one: {value}\n")
    records = run_checks(ref("items.*"), repo)
    assert results(records, "references_must_resolve") == [expected]
    assert records[0]["path"].endswith(f"={value}")


def test_reference_star_expands_one_level_only(tmp_path):
    repo = refs_repo(tmp_path, "items:\n  one:\n    deep: real/gone.py\n")
    assert run_checks(ref("items.*"), repo) == []
    assert results(run_checks(ref("items.*.deep"), repo), "references_must_resolve") == [
        "FAIL"
    ]


@pytest.mark.parametrize(
    "entry",
    [
        "nope.yaml::symbol",
        {"file": "nope.yaml", "key_path": "a"},
        {"file": "conf.yaml::sym", "key_path": "a"},
        "has space.txt",
        "a -> b",
        42,
    ],
)
def test_unresolvable_reference_entries_fail(tmp_path, entry):
    repo = refs_repo(tmp_path, "a: 1")
    records = run_checks({"references_must_resolve": [entry]}, repo)
    assert results(records, "references_must_resolve") == ["FAIL"]


def test_empty_string_under_key_path_is_not_a_reference(tmp_path):
    repo = refs_repo(tmp_path, "items:\n  one: ''\n")
    assert run_checks(ref("items.*"), repo) == []


@pytest.mark.xfail(
    strict=True,
    reason="_looks_like_file_path treats any value containing '/' as a path, "
    "so URLs under a key_path are checked as references",
)
def test_url_under_key_path_is_not_a_reference(tmp_path):
    repo = refs_repo(tmp_path, "items:\n  one: https://example.com/a\n")
    assert run_checks(ref("items.*"), repo) == []


# --- behaviour 5: dual_gate_roots ---------------------------------------------


def make_origin(tmp_path: Path, name: str, branch: str) -> Path:
    bare = tmp_path / f"{name}.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    work = make_repo(tmp_path / f"{name}-work", {f"{name}.txt": name})
    git(work, "checkout", "-q", "-B", branch)
    commit_all(work)
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "origin", branch)
    clone = tmp_path / f"{name}-clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    return clone


@pytest.fixture
def gate_tmp(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "tmp"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def test_dual_gate_roots_yield_base_branch_worktrees_and_clean_up(tmp_path, gate_tmp):
    primary = make_origin(tmp_path, "primary", "main")
    secondary = make_origin(tmp_path, "secondary", "main")
    with dual_gate_roots(primary, secondary, "main") as (p, s):
        assert (p / "primary.txt").read_text() == "primary"
        assert (s / "secondary.txt").read_text() == "secondary"
        assert p.parent == gate_tmp
    assert list(gate_tmp.iterdir()) == []


def test_dual_gate_roots_clean_up_when_body_raises(tmp_path, gate_tmp):
    primary = make_origin(tmp_path, "primary", "main")
    secondary = make_origin(tmp_path, "secondary", "main")
    with pytest.raises(RuntimeError, match="boom"):
        with dual_gate_roots(primary, secondary, "main"):
            raise RuntimeError("boom")
    assert list(gate_tmp.iterdir()) == []


def test_dual_gate_roots_remove_primary_when_secondary_cannot_materialize(
    tmp_path, gate_tmp
):
    primary = make_origin(tmp_path, "primary", "main")
    secondary = make_origin(tmp_path, "secondary", "dev")
    with pytest.raises(GateMaterializationError):
        with dual_gate_roots(primary, secondary, "main"):
            pytest.fail("body must not run")
    assert list(gate_tmp.iterdir()) == []


# --- behaviour 8: post_merge and removed_trees --------------------------------


def test_known_post_merge_items_produce_no_failure(tmp_path):
    items = [
        {"kind": "stable_install", "repo": "r", "path": "p"},
        {"kind": "tag", "repo": "r", "tag": "v1"},
        {"kind": "restart", "processes": ["x"]},
    ]
    assert run_checks({"post_merge": items}, tmp_path) == []


@pytest.mark.parametrize(
    "item",
    [
        {"kind": "bogus"},
        "not a mapping",
        {"kind": "manual_check"},
        {"kind": "manual_check", "description": "  "},
    ],
)
def test_invalid_post_merge_items_fail(tmp_path, item):
    records = run_checks({"post_merge": [item]}, tmp_path)
    assert [r["result"] for r in records] == ["FAIL"]


def test_post_merge_must_be_a_list(tmp_path):
    records = run_checks({"post_merge": {"kind": "tag"}}, tmp_path)
    assert [r["result"] for r in records] == ["FAIL"]


def test_manual_check_with_description_is_manual(tmp_path):
    items = [{"kind": "manual_check", "description": "look at it"}]
    (rec,) = run_checks({"post_merge": items}, tmp_path)
    assert (rec["result"], rec["detail"]) == ("MANUAL", "look at it")


def test_removed_trees_follow_base_ref(tmp_path):
    repo = make_repo(tmp_path / "r", {"old/a.py": "x", "keep/b.py": "y"})
    commit_all(repo)
    records = run_checks({"removed_trees": ["old", "gone"]}, repo, base_ref="HEAD")
    assert [(r["path"], r["result"]) for r in records] == [
        ("old", "FAIL"),
        ("gone", "PASS"),
    ]
    assert "old/a.py" in records[0]["detail"]
