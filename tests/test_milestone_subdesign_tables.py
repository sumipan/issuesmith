"""Sub change tables, deletion rules and the acceptance-criteria contract."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.milestone_subdesign_rules import MilestoneSubdesignRules

pytestmark = pytest.mark.usefixtures("tmp_config")

IMPL = "src/pkg/widget.py"
TEST = "tests/test_widget.py"
OLD = "src/pkg/legacy_mod.py"
REFERRER = "scripts/run_legacy.sh"


def no_deps() -> str:
    return get_config().language.no_deps_word


def _row(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = [_row(*header), "|" + "|".join("---" for _ in header) + "|"]
    return "\n".join(lines + [_row(*r) for r in rows])


def build_body(
    subs: list[dict],
    deps: list[str] | None = None,
    allow: list[str] | None = None,
    parent_paths: list[str] | None = None,
    impact: str | None = None,
    meta_repo: str | None = None,
) -> str:
    """Parent body; each sub is ``{"files": [(path, type)], ...}``.

    Optional sub keys: ``policy``, ``ac`` (raw AC text), ``header`` (change-table
    header override), ``repo`` (repository cell override).
    """
    cfg = get_config()
    sec = cfg.sections
    prefix = cfg.language.sub_header_prefix
    scope, policy, changed, ac = cfg.sub_design_subsections
    deps = deps or [cfg.language.no_deps_word] * len(subs)
    sub_paths = [p for s in subs for p, _ in s["files"]]
    allow = sub_paths if allow is None else allow
    parent_paths = sub_paths if parent_paths is None else parent_paths
    allow_text = "\n".join(f"  - {p}" for p in allow)
    out = [
        f"```yaml\ntarget_repo: {meta_repo or cfg.repo}\nbase_branch: main\n"
        f"allow_paths:\n{allow_text}\n```",
        "",
        f"## {sec['milestone']}",
        "",
        f"### {sec['sub_plan']}",
        "",
        _table(
            cfg.language.sub_plan_columns,
            [
                (str(i), f"title {i}", cfg.repo, f"content {i}", deps[i - 1])
                for i in range(1, len(subs) + 1)
            ],
        ),
        "",
        f"## {sec['changed_files']}",
        "",
        _table(
            cfg.language.change_table_columns,
            [(cfg.repo, p, "modify", "parent row") for p in parent_paths],
        ),
        "",
    ]
    if impact is not None:
        out += [f"## {sec['impact_survey']}", "", impact, ""]
    out += [f"## {sec['design']}", ""]
    for i, sub in enumerate(subs, start=1):
        header = sub.get("header", cfg.language.change_table_columns)
        repo = sub.get("repo", cfg.repo)
        rows = [(repo, p, t, "row detail")[: len(header)] for p, t in sub["files"]]
        out += [
            f"#### {prefix}{i}: title {i}",
            "",
            f"**{scope}**",
            f"scope of unit {i}",
            "",
            f"**{policy}**",
            sub.get("policy", f"keep unit {i} small"),
            "",
            f"**{changed}**:",
            _table(header, rows),
            "",
            f"**{ac}**",
            sub.get("ac", "- [ ] first check\n- [ ] second check\n- [ ] third check"),
            "",
        ]
    return "\n".join(out)


def run(body: str) -> list[Violation]:
    return MilestoneSubdesignRules().check(body, [get_config().milestone_label])


def ids(body: str) -> set[str]:
    return {v.rule_id for v in run(body)}


def split_subs(**sub_1: object) -> list[dict]:
    return [{"files": [(IMPL, "modify")], **sub_1}, {"files": [(TEST, "modify")]}]


def git_repo(root: Path, files: dict[str, str]) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    git("add", ".")
    git(
        "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
        "commit", "-q", "-m", "fixture",
    )


def test_clean_parent_has_no_table_violations():
    assert run(build_body(split_subs(), deps=[no_deps(), "#1"])) == []


def test_mirror_test_in_sibling_sub_is_reported():
    assert "milestone_subdesign.behavior_test_in_sibling" in ids(build_body(split_subs()))


def test_declared_dependency_allows_mirror_test_in_sibling():
    body = build_body(split_subs(), deps=[no_deps(), "#1"])
    assert "milestone_subdesign.behavior_test_in_sibling" not in ids(body)


def test_deleted_file_with_unowned_referrer_is_orphan(tmp_path: Path):
    git_repo(tmp_path, {OLD: "x = 1\n", REFERRER: f"python {OLD}\n"})
    delete = get_config().language.delete_words[0]
    body = build_body([{"files": [(OLD, delete)]}, {"files": [(IMPL, "modify")]}],
                      allow=[OLD, IMPL])
    assert "milestone_subdesign.deletion_reference_orphan" in ids(body)


def test_referrer_in_a_sub_table_clears_orphan(tmp_path: Path):
    git_repo(tmp_path, {OLD: "x = 1\n", REFERRER: f"python {OLD}\n"})
    delete = get_config().language.delete_words[0]
    body = build_body(
        [{"files": [(OLD, delete), (REFERRER, "modify")]}, {"files": [(IMPL, "modify")]}]
    )
    assert "milestone_subdesign.deletion_reference_orphan" not in ids(body)


def test_referrer_owned_by_undeclared_sibling_is_reported(tmp_path: Path):
    git_repo(tmp_path, {OLD: "x = 1\n", REFERRER: f"python {OLD}\n"})
    delete = get_config().language.delete_words[0]
    subs = [{"files": [(OLD, delete)]}, {"files": [(REFERRER, "modify")]}]
    rule = "milestone_subdesign.deletion_referrer_in_sibling_without_dependency"
    assert rule in ids(build_body(subs, allow=[OLD]))
    assert rule not in ids(build_body(subs, deps=["#2", no_deps()], allow=[OLD]))


def test_table_with_too_few_columns_violates_schema():
    header = get_config().language.change_table_columns[:3]
    body = build_body(split_subs(header=header))
    assert "milestone_subdesign.table_schema" in ids(body)


def test_table_with_wrong_column_names_violates_schema():
    header = ("Repo", "Path", "Kind", "Notes")
    body = build_body(split_subs(header=header))
    assert "milestone_subdesign.table_schema" in ids(body)


def _ac_with(key: str, path: str) -> str:
    return (
        "- [ ] first check\n- [ ] second check\n- [ ] third check\n"
        f"```yaml\n{key}:\n  - {path}\n```"
    )


def test_deleted_path_in_paths_must_exist_is_reported():
    delete = get_config().language.delete_words[0]
    subs = [{"files": [(OLD, delete)], "ac": _ac_with("paths_must_exist", OLD)}]
    assert "milestone_subdesign.deleted_path_in_paths_must_exist" in ids(build_body(subs))


def test_deleted_path_in_paths_must_not_exist_is_clean():
    delete = get_config().language.delete_words[0]
    subs = [{"files": [(OLD, delete)], "ac": _ac_with("paths_must_not_exist", OLD)}]
    assert "milestone_subdesign.deleted_path_in_paths_must_exist" not in ids(build_body(subs))


def test_missing_subsection_is_reported():
    name = get_config().sub_design_subsections[1]
    body = build_body(split_subs()).replace(f"**{name}**", "plain text", 1)
    assert "milestone_subdesign.subsection_missing" in ids(body)


def test_repository_outside_metadata_is_reported():
    body = build_body(split_subs(repo="other/unlisted"))
    assert "milestone_subdesign.repo_mismatch" in ids(body)


def test_too_few_acceptance_items_are_reported():
    body = build_body(split_subs(ac="- [ ] only one check"))
    assert "milestone_subdesign.ac_count" in ids(body)


def test_vague_acceptance_word_is_reported():
    vague = get_config().language.vague_ac_words[0]
    ac = f"- [ ] it runs {vague}\n- [ ] second check\n- [ ] third check"
    assert "milestone_subdesign.ac_vague_word" in ids(build_body(split_subs(ac=ac)))


def test_sub_path_missing_from_parent_is_reported():
    body = build_body(split_subs(), parent_paths=[IMPL], allow=[IMPL, TEST])
    assert "milestone_subdesign.file_union_missing_in_parent" in ids(body)


def test_parent_path_missing_from_subs_is_reported():
    body = build_body(split_subs(), parent_paths=[IMPL, TEST, "src/pkg/extra.py"])
    assert "milestone_subdesign.file_union_missing_in_subs" in ids(body)


def test_path_in_two_subs_is_duplicate():
    subs = [{"files": [(IMPL, "modify")]}, {"files": [(IMPL, "modify")]}]
    assert "milestone_subdesign.file_union_duplicate" in ids(build_body(subs))


def test_impact_survey_reference_outside_tables_is_reported():
    body = build_body(split_subs(), impact="See `src/pkg/elsewhere.py` for context.")
    assert "milestone_subdesign.impact_scope_pollution" in ids(body)


def test_impact_survey_reference_inside_tables_is_clean():
    body = build_body(split_subs(), impact=f"See `{IMPL}` for context.")
    assert "milestone_subdesign.impact_scope_pollution" not in ids(body)


def test_sub_with_more_files_than_the_limit_is_reported():
    limit = get_config().scope_size.max_files
    files = [(f"src/pkg/mod_{n}.py", "modify") for n in range(limit + 1)]
    body = build_body([{"files": files}])
    assert "milestone_subdesign.sub_too_many_files" in ids(body)


def test_sub_with_files_at_the_limit_is_clean():
    limit = get_config().scope_size.max_files
    files = [(f"src/pkg/mod_{n}.py", "modify") for n in range(limit)]
    assert "milestone_subdesign.sub_too_many_files" not in ids(build_body([{"files": files}]))


def test_standalone_failure_with_full_suite_criterion_contradicts():
    ac = "- [ ] all tests pass\n- [ ] second check\n- [ ] third check"
    policy = "This sub alone fails the tests until the follow-up lands."
    body = build_body(split_subs(policy=policy, ac=ac))
    assert "milestone_subdesign.sub_ac_contradiction" in ids(body)


def test_full_suite_criterion_without_standalone_failure_is_clean():
    ac = "- [ ] all tests pass\n- [ ] second check\n- [ ] third check"
    assert "milestone_subdesign.sub_ac_contradiction" not in ids(
        build_body(split_subs(ac=ac))
    )
