"""Diff scope checks, derived allow paths and pull request lookup in ``issuesmith.pr_scope``."""
from __future__ import annotations

import json
import urllib.parse

import pytest

from issuesmith.pr_scope import (
    DIFF_LINES_FALLBACK,
    DerivedAllowPathsError,
    check_pr_diff_scope,
    check_pr_scope_with_derived,
    derived_allow_paths_from_result,
    find_pr_for_branch,
    pr_diff_lines,
)

REPO = "acme/widgets"
BRANCH = "feat/x"
FORBIDDEN = ["*.jsonl", "*.pid", "*.lock"]


def _rules(violations):
    return [(v.rule_id, v.location) for v in violations]


def _check(files, allow, **kw):
    kw.setdefault("forbidden_patterns", FORBIDDEN)
    kw.setdefault("forbidden_except", [])
    return check_pr_diff_scope(files, allow, **kw)


# --- behaviours 1 and 2: out of scope / forbidden / exemptions ---


def test_file_outside_allow_paths_is_out_of_scope():
    got = _check(["src/a.py", "docs/b.md"], ["src/**"])
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "docs/b.md")]


def test_forbidden_pattern_reported_even_inside_allow_paths():
    got = _check(["src/run.pid"], ["src/**"])
    assert _rules(got) == [("pr_diff_scope.forbidden_path", "src/run.pid")]
    assert got[0].auto_fixable is False


def test_empty_allow_paths_only_checks_forbidden():
    assert _check(["anything.py"], []) == []
    assert _rules(_check(["x.lock"], [])) == [("pr_diff_scope.forbidden_path", "x.lock")]


def test_leading_dot_slash_is_ignored_on_file_and_allow_path():
    assert _check(["./src/a.py"], ["./src/**"]) == []
    got = _check(["./docs/b.md"], ["src/**"])
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "./docs/b.md")]
    got = _check(["./x.pid"], ["./**"])
    assert _rules(got) == [("pr_diff_scope.forbidden_path", "./x.pid")]


def test_forbidden_except_skips_forbidden_but_still_needs_allow_path():
    assert _check(["keep/a.jsonl"], ["keep/**"], forbidden_except=["keep/*"]) == []
    got = _check(["keep/a.jsonl"], ["src/**"], forbidden_except=["keep/*"])
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "keep/a.jsonl")]


@pytest.mark.parametrize(
    "path", ["tests/fixtures/a.jsonl", "tests/scripts/fixtures/x/a.jsonl"]
)
def test_fixture_dirs_skip_forbidden_but_still_need_allow_path(path):
    assert _check([path], ["tests/**"]) == []
    got = _check([path], ["src/**"])
    assert _rules(got) == [("pr_diff_scope.out_of_scope", path)]


def test_forbidden_except_read_from_config_when_not_given(tmp_config):
    got = check_pr_diff_scope(["x.pid"], ["**"], forbidden_patterns=FORBIDDEN)
    assert _rules(got) == [("pr_diff_scope.forbidden_path", "x.pid")]


def test_forbidden_patterns_read_from_config_when_not_given(tmp_config):
    got = check_pr_diff_scope(["x.pid", "ok.py"], ["**"], forbidden_except=[])
    assert _rules(got) == [("pr_diff_scope.forbidden_path", "x.pid")]


# --- behaviour 3: publish-only edits ---

VERSION_PATCH = "--- a/pyproject.toml\n+++ b/pyproject.toml\n@@ -1 +1 @@\n-version = \"1\"\n+version = \"2\"\n"


def test_pyproject_version_only_patch_is_not_a_violation():
    entries = [{"filename": "pyproject.toml", "patch": VERSION_PATCH}]
    assert _check(["pyproject.toml"], ["src/**"], file_entries=entries) == []


def test_pyproject_other_change_is_checked():
    patch = VERSION_PATCH + "+name = \"x\"\n"
    entries = [{"filename": "pyproject.toml", "patch": patch}]
    got = _check(["pyproject.toml"], ["src/**"], file_entries=entries)
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "pyproject.toml")]


def test_pyproject_without_entry_or_patch_is_checked():
    assert _rules(_check(["pyproject.toml"], ["src/**"])) == [
        ("pr_diff_scope.out_of_scope", "pyproject.toml")
    ]
    entries = [{"filename": "pyproject.toml", "patch": None}]
    assert _check(["pyproject.toml"], ["src/**"], file_entries=entries) != []
    other = [{"filename": "other.toml", "patch": VERSION_PATCH}]
    assert _check(["pyproject.toml"], ["src/**"], file_entries=other) != []


def test_changelog_append_only_is_not_a_violation():
    entries = [{"filename": "CHANGELOG.md", "additions": 3, "deletions": 0}]
    assert _check(["CHANGELOG.md"], ["src/**"], file_entries=entries) == []
    entries = [{"filename": "CHANGELOG.md", "additions": 3}]
    assert _check(["CHANGELOG.md"], ["src/**"], file_entries=entries) == []


def test_changelog_with_deletion_or_no_entry_is_checked():
    entries = [{"filename": "CHANGELOG.md", "additions": 3, "deletions": 1}]
    assert _rules(_check(["CHANGELOG.md"], ["src/**"], file_entries=entries)) == [
        ("pr_diff_scope.out_of_scope", "CHANGELOG.md")
    ]
    assert _check(["CHANGELOG.md"], ["src/**"]) != []
    assert _check(["CHANGELOG.md"], ["src/**"], file_entries=[{"x": 1}, "junk"]) != []


# --- behaviour 4: derived_allow_paths_from_result ---


def _result(tmp_path, text):
    p = tmp_path / "result.md"
    p.write_text(text)
    return p


def test_derived_paths_read_from_block(tmp_path):
    p = _result(
        tmp_path,
        "status: ok\nderived_allow_paths:\n  - ./tests/a.py\n  - tests/**/*.py\nnext: 1\n  - ignored\n",
    )
    assert derived_allow_paths_from_result(p) == ["tests/a.py", "tests/**/*.py"]
    assert derived_allow_paths_from_result(str(p)) == ["tests/a.py", "tests/**/*.py"]


def test_derived_paths_missing_file_or_block_is_empty(tmp_path):
    assert derived_allow_paths_from_result(tmp_path / "nope.md") == []
    assert derived_allow_paths_from_result(_result(tmp_path, "status: ok\n")) == []


@pytest.mark.parametrize("entry", ["/etc/passwd", "../x.py", "a/../b.py"])
def test_derived_paths_reject_absolute_and_parent(tmp_path, entry):
    p = _result(tmp_path, f"derived_allow_paths:\n  - {entry}\n")
    with pytest.raises(DerivedAllowPathsError):
        derived_allow_paths_from_result(p)


def test_derived_paths_reject_non_path_argument():
    with pytest.raises(TypeError):
        derived_allow_paths_from_result(123)  # type: ignore[arg-type]


# --- behaviour 5: check_pr_scope_with_derived ---


def _detail(*names):
    return {"files": [{"filename": n} for n in names]}


def test_derived_list_unions_with_allow_paths(tmp_config):
    got = check_pr_scope_with_derived(
        _detail("src/a.py", "tests/t.py", "docs/d.md"),
        ["src/**"],
        derived_allow_paths=["tests/t.py"],
        forbidden_patterns=FORBIDDEN,
    )
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "docs/d.md")]


def test_derived_paths_read_from_result_path(tmp_path, tmp_config):
    p = _result(tmp_path, "derived_allow_paths:\n  - tests/t.py\n")
    got = check_pr_scope_with_derived(
        _detail("src/a.py", "tests/t.py", "tests/u.py"),
        ["src/**"],
        result_path=p,
        forbidden_patterns=FORBIDDEN,
    )
    assert _rules(got) == [("pr_diff_scope.out_of_scope", "tests/u.py")]


def test_derived_still_reports_forbidden(tmp_config):
    got = check_pr_scope_with_derived(
        _detail("run.pid"), ["src/**"], derived_allow_paths=["run.pid"],
        forbidden_patterns=FORBIDDEN,
    )
    assert _rules(got) == [("pr_diff_scope.forbidden_path", "run.pid")]


def test_no_detail_or_no_files_is_clean(tmp_config):
    assert check_pr_scope_with_derived(None, ["src/**"]) == []
    assert check_pr_scope_with_derived({}, ["src/**"]) == []
    assert check_pr_scope_with_derived({"files": [{"x": 1}, "s"]}, ["src/**"]) == []


# --- behaviour 6: find_pr_for_branch / pr_diff_lines ---


class _ApiForge:
    """Delegates to the real local forge and answers raw REST paths from a dict."""

    def __init__(self, inner, answers):
        self._inner = inner
        self.answers = answers

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def api_request(self, path, **kwargs):
        if path in self.answers:
            answer = self.answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer
        raise KeyError(path)


HEAD_PATH = f"repos/{REPO}/pulls?head={urllib.parse.quote(f'acme:{BRANCH}', safe='')}&state=open"
LIST_PATH = f"repos/{REPO}/pulls?state=open&per_page=100"


@pytest.fixture
def forge(tmp_config, tmp_path, monkeypatch, local_forge_root):
    from ghdag.forge import get_forge

    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return get_forge()


def _make_pr(forge, tmp_path, *, additions=None, deletions=None):
    """Create a real local pull request and record additions/deletions on it."""
    forge.pr_create("main", BRANCH, "t", "body", repo=REPO)
    (path,) = (tmp_path / "forge" / ".forge" / "pulls").glob("*.json")
    data = json.loads(path.read_text())
    data["additions"], data["deletions"] = additions, deletions
    path.write_text(json.dumps(data))
    return data["number"]


def _head(number, ref=BRANCH):
    return [{"number": number, "head": {"ref": ref}}]


def test_found_by_head_branch(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {HEAD_PATH: _head(n)})
    number, detail = find_pr_for_branch(client, REPO, f" {BRANCH} ")
    assert number == n and detail["number"] == n


def test_head_branch_wins_over_body_refs(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {
        HEAD_PATH: _head(n),
        LIST_PATH: [{"number": 999, "body": "Refs #7"}],
    })
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=7)[0] == n


def test_head_with_other_ref_is_ignored(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {HEAD_PATH: _head(n, ref="other"), LIST_PATH: []})
    assert find_pr_for_branch(client, REPO, BRANCH) == (None, None)


def test_found_by_refs_in_pr_body(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {
        HEAD_PATH: [],
        LIST_PATH: [
            {"number": 997, "body": None},
            {"number": "x", "body": "Refs #7"},
            {"number": n, "body": "fix\n\nRefs #7"},
        ],
    })
    number, detail = find_pr_for_branch(client, REPO, BRANCH, issue_number=7)
    assert number == n and detail["number"] == n


def test_body_refs_win_over_issue_body_link(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {
        HEAD_PATH: [],
        LIST_PATH: [{"number": 999, "body": ""}, {"number": n, "body": "Refs #7"}],
    })
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=7, issue_body="see #999")[0] == n


def test_found_by_issue_body_link(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    listing = [{"number": 5, "body": ""}, {"number": n, "body": ""}]
    client = _ApiForge(forge, {HEAD_PATH: [], LIST_PATH: listing})
    body = f"see https://github.com/{REPO}/pull/{n}"
    assert find_pr_for_branch(client, REPO, BRANCH, issue_body=body)[0] == n
    # "#N" must not match inside a longer number
    client = _ApiForge(forge, {HEAD_PATH: [], LIST_PATH: [{"number": 1, "body": ""}]})
    assert find_pr_for_branch(client, REPO, BRANCH, issue_body="see #12")[0] is None
    assert find_pr_for_branch(client, REPO, BRANCH, issue_body="see #1")[0] == 1


def test_nothing_matches_returns_none_and_fallback(forge):
    client = _ApiForge(forge, {HEAD_PATH: [], LIST_PATH: []})
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=3, issue_body="#3") == (None, None)
    assert pr_diff_lines(client, REPO, BRANCH, issue_number=3) == DIFF_LINES_FALLBACK


def test_api_errors_and_missing_owner_degrade_to_none(forge, capsys):
    client = _ApiForge(forge, {HEAD_PATH: RuntimeError("boom"), LIST_PATH: RuntimeError("boom")})
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=1, issue_body="#1") == (None, None)
    assert "PR list failed" in capsys.readouterr().err
    assert find_pr_for_branch(client, "norepo", BRANCH) == (None, None)
    assert "skip PR search" in capsys.readouterr().err
    assert find_pr_for_branch(client, REPO, "  ") == (None, None)
    client = _ApiForge(forge, {HEAD_PATH: {"not": "list"}, LIST_PATH: {"not": "list"}})
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=1) == (None, None)


def test_pr_get_failure_gives_number_without_detail(forge):
    client = _ApiForge(forge, {HEAD_PATH: _head(4242)})
    assert find_pr_for_branch(client, REPO, BRANCH) == (4242, None)
    assert pr_diff_lines(client, REPO, BRANCH) == DIFF_LINES_FALLBACK


def test_pr_diff_lines_sums_additions_and_deletions(forge, tmp_path):
    n = _make_pr(forge, tmp_path, additions=30, deletions=12)
    client = _ApiForge(forge, {HEAD_PATH: _head(n)})
    assert pr_diff_lines(client, REPO, BRANCH) == 42


def test_pr_diff_lines_zero_when_found_with_zero_counts(forge, tmp_path):
    n = _make_pr(forge, tmp_path, additions=0, deletions=0)
    client = _ApiForge(forge, {HEAD_PATH: _head(n)})
    assert pr_diff_lines(client, REPO, BRANCH) == 0


def test_pr_diff_lines_fallback_when_counts_unknown(forge, tmp_path):
    n = _make_pr(forge, tmp_path)
    client = _ApiForge(forge, {HEAD_PATH: _head(n)})
    assert pr_diff_lines(client, REPO, BRANCH) == DIFF_LINES_FALLBACK


def test_refs_marker_does_not_match_longer_issue_number(forge):
    client = _ApiForge(forge, {HEAD_PATH: [], LIST_PATH: [{"number": 998, "body": "Refs #70"}]})
    assert find_pr_for_branch(client, REPO, BRANCH, issue_number=7)[0] is None


ALL_PATH = f"repos/{REPO}/pulls?state=all&per_page=100"


def test_find_pr_body_refs_uses_digit_boundary(forge):
    from issuesmith.merge import find_pr

    other = _ApiForge(forge, {LIST_PATH: [{"number": 998, "body": "Refs #70"}], ALL_PATH: []})
    assert find_pr(other, REPO, "", 7).number is None

    hit = _ApiForge(forge, {
        LIST_PATH: [{"number": 998, "body": "Refs #70"}, {"number": 12, "body": "x\n\nRefs #7"}],
        ALL_PATH: [],
    })
    got = find_pr(hit, REPO, "", 7)
    assert got.number == 12 and got.stage == "body_refs"

    closed = _ApiForge(forge, {
        LIST_PATH: [],
        ALL_PATH: [{"number": 998, "state": "closed", "body": "Refs #70"}],
    })
    assert find_pr(closed, REPO, "", 7).number is None


def test_find_pr_title_uses_digit_boundary(forge):
    from issuesmith.merge import find_pr

    other = _ApiForge(forge, {LIST_PATH: [{"number": 998, "title": "work for #70"}], ALL_PATH: []})
    assert find_pr(other, REPO, "", 7).number is None

    hit = _ApiForge(forge, {
        LIST_PATH: [{"number": 998, "title": "work for #70"}, {"number": 12, "title": "work for #7"}],
        ALL_PATH: [],
    })
    got = find_pr(hit, REPO, "", 7)
    assert got.number == 12 and got.stage == "title"

    closed = _ApiForge(forge, {
        LIST_PATH: [],
        ALL_PATH: [{"number": 998, "state": "closed", "title": "work for #70"}],
    })
    assert find_pr(closed, REPO, "", 7).number is None

    closed_hit = _ApiForge(forge, {
        LIST_PATH: [],
        ALL_PATH: [{"number": 5, "state": "closed", "title": "work for #7"}],
    })
    assert find_pr(closed_hit, REPO, "", 7).stage == "closed"
