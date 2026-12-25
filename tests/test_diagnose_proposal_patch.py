"""``parse_proposal``: last block wins, refusal reasons, body_patch matching, payload checks."""
from __future__ import annotations

import pytest
import yaml

from issuesmith.andon import diagnosis_signature
from issuesmith.config import get_config
from issuesmith.diagnose import ProposalError, parse_proposal

BODY = "line1\nline2\nline3\nline4\nline5\nline6\n"
RECORD = {
    "id": "a1",
    "issue": 1,
    "rule_id": "rule.a",
    "facts": {},
    "fix_kinds": ["edit_issue", "clean_env", "fix_line", "review_override"],
}


@pytest.fixture
def cfg(tmp_config):
    return get_config()


def block(data) -> str:
    return "```andon-diagnosis\n" + yaml.safe_dump(data, sort_keys=False) + "```\n"


def raw_block(text: str) -> str:
    return "```andon-diagnosis\n" + text + "\n```\n"


def parse(text, cfg, *, body=BODY, record=RECORD, **kw):
    return parse_proposal(text, andon_record=record, issue_body=body, config=cfg, **kw)


def edit(patch, **extra):
    return block({"fix_kind": "edit_issue", "summary": "s", "body_patch": patch, **extra})


GOOD_PATCH = "--- issue.md\n+++ issue.md\n@@ -2,2 +2,2 @@\n line2\n-line3\n+LINE3\n"


# --- behaviour 3 ---------------------------------------------------------------


def test_last_block_wins(cfg):
    first = block({"fix_kind": "diagnose", "summary": "first", "unknowns": ["a"]})
    last = block({"fix_kind": "diagnose", "summary": "last", "unknowns": ["b"]})
    p = parse(f"{first}\ntext\n{last}", cfg)
    assert p.summary == "last" and p.payload == {"unknowns": ["b"]}


def test_valid_first_block_does_not_rescue_invalid_last(cfg):
    first = block({"fix_kind": "diagnose", "summary": "ok", "unknowns": ["a"]})
    with pytest.raises(ProposalError, match="fix_kind"):
        parse(first + block({"summary": "x"}), cfg)


def test_missing_block(cfg):
    with pytest.raises(ProposalError, match="missing andon-diagnosis block"):
        parse("no block here\n```yaml\nfix_kind: diagnose\n```", cfg)


@pytest.mark.parametrize("text", ["- a\n- b", "just text", ""])
def test_yaml_not_a_mapping(cfg, text):
    with pytest.raises(ProposalError, match="mapping"):
        parse(raw_block(text), cfg)


def test_invalid_yaml(cfg):
    with pytest.raises(ProposalError, match="invalid proposal yaml"):
        parse(raw_block("a: [unclosed"), cfg)


@pytest.mark.parametrize("data", [{"summary": "s"}, {"fix_kind": "  ", "summary": "s"}, {"fix_kind": 3, "summary": "s"}])
def test_missing_fix_kind(cfg, data):
    with pytest.raises(ProposalError, match="fix_kind is required"):
        parse(block(data), cfg)


def test_disallowed_fix_kind(cfg):
    rec = {**RECORD, "fix_kinds": ["clean_env"]}
    with pytest.raises(ProposalError, match="fix_kind not allowed"):
        parse(block({"fix_kind": "edit_issue", "summary": "s", "allow_paths_add": ["a"]}), cfg, record=rec)


def test_diagnose_is_always_allowed_and_explicit_list_overrides(cfg):
    rec = {**RECORD, "fix_kinds": []}
    data = {"fix_kind": "diagnose", "summary": "s", "unknowns": ["u"]}
    assert parse(block(data), cfg, record=rec).fix_kind == "diagnose"
    with pytest.raises(ProposalError, match="fix_kind not allowed"):
        parse(block(data), cfg, allowed_fix_kinds=["clean_env"])


@pytest.mark.parametrize("summary", [None, "", "   ", 5, "x" * 1001])
def test_bad_summary(cfg, summary):
    data = {"fix_kind": "diagnose", "unknowns": ["u"]}
    if summary is not None:
        data["summary"] = summary
    with pytest.raises(ProposalError, match="summary"):
        parse(block(data), cfg)


def test_keys_not_permitted_for_fix_kind(cfg):
    data = {"fix_kind": "diagnose", "summary": "s", "unknowns": ["u"], "steps": ["a"], "body": "b"}
    with pytest.raises(ProposalError, match="unexpected keys: body, steps"):
        parse(block(data), cfg)


def test_unknown_fix_kind_refused_even_when_allowed(cfg):
    with pytest.raises(ProposalError, match="unknown fix_kind"):
        parse(block({"fix_kind": "mystery", "summary": "s"}), cfg, allowed_fix_kinds=["mystery"])


# --- behaviour 4: body_patch ---------------------------------------------------


def test_matching_patch_accepted(cfg):
    p = parse(edit(GOOD_PATCH), cfg)
    assert p.fix_kind == "edit_issue"
    assert p.payload["body_patch"] == GOOD_PATCH.strip()
    assert p.payload["allow_paths_add"] == [] and p.payload["allow_paths_remove"] == []


@pytest.mark.parametrize(
    "patch",
    [
        "--- a/issue.md\n+++ b/issue.md\n@@ -1 +1 @@\n-line1\n+L1\n",
        "--- issue.md\t2030\n+++ issue.md\t2030\n@@ -1,1 +1,1 @@\n-line1\n+L1\n",
    ],
)
def test_header_variants_accepted(cfg, patch):
    assert parse(edit(patch), cfg).payload["body_patch"] == patch.strip()


def test_pure_insertion_hunk_accepted(cfg):
    patch = "--- issue.md\n+++ issue.md\n@@ -2,0 +3 @@\n+new\n"
    assert parse(edit(patch), cfg).fix_kind == "edit_issue"


def test_two_ordered_hunks_accepted(cfg):
    patch = (
        "--- issue.md\n+++ issue.md\n"
        "@@ -1,1 +1,1 @@\n-line1\n+A\n"
        "@@ -5,1 +5,1 @@\n-line5\n+B\n"
    )
    assert parse(edit(patch), cfg).fix_kind == "edit_issue"


def _refused(cfg, patch, match, body=BODY):
    with pytest.raises(ProposalError, match=match):
        parse(edit(patch), cfg, body=body)


def test_patch_for_other_file(cfg):
    _refused(cfg, "--- other.md\n+++ other.md\n@@ -1 +1 @@\n-line1\n+x\n", "issue.md only")


def test_patch_with_second_file_pair(cfg):
    patch = GOOD_PATCH + "--- issue.md\n+++ issue.md\n@@ -5 +5 @@\n-line5\n+x\n"
    _refused(cfg, patch, "issue.md only")


def test_patch_without_headers_or_hunks(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n", "issue.md only")
    _refused(cfg, "@@ -1 +1 @@\n-line1\n+x\n", "issue.md only")


def test_removed_line_differs(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -3 +3 @@\n-other\n+x\n", "hunk mismatch")


def test_context_line_differs(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -2,2 +2,2 @@\n nope\n-line3\n+x\n", "hunk mismatch")


def test_hunk_at_wrong_line_number(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -4,1 +4,1 @@\n-line3\n+x\n", "hunk mismatch")


def test_hunk_past_end_of_body(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -9 +9 @@\n-line1\n+x\n", "range is invalid")


def test_wrong_old_count(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -2,3 +2,2 @@\n line2\n-line3\n+x\n", "count mismatch")


def test_wrong_new_count(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -2,2 +2,3 @@\n line2\n-line3\n+x\n", "count mismatch")


def test_overlapping_hunks(cfg):
    patch = (
        "--- issue.md\n+++ issue.md\n"
        "@@ -2,2 +2,2 @@\n line2\n-line3\n+A\n"
        "@@ -3,1 +3,1 @@\n-line3\n+B\n"
    )
    _refused(cfg, patch, "overlap")


def test_out_of_order_hunks(cfg):
    patch = (
        "--- issue.md\n+++ issue.md\n"
        "@@ -5,1 +5,1 @@\n-line5\n+A\n"
        "@@ -1,1 +1,1 @@\n-line1\n+B\n"
    )
    _refused(cfg, patch, "overlap or are out of order")


def test_invalid_hunk_header_and_line(cfg):
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ nonsense @@\n-line1\n", "invalid body_patch hunk header")
    _refused(cfg, "--- issue.md\n+++ issue.md\n@@ -1 +1 @@\n?line1\n", "invalid body_patch hunk line")


def test_patch_must_be_string_and_edit_needs_a_change(cfg):
    with pytest.raises(ProposalError, match="body_patch must be a string"):
        parse(edit(["x"]), cfg)
    with pytest.raises(ProposalError, match="non-empty change"):
        parse(block({"fix_kind": "edit_issue", "summary": "s"}), cfg)
    with pytest.raises(ProposalError, match="non-empty change"):
        parse(edit("   "), cfg)


def test_allow_paths_accepted_and_stripped(cfg):
    data = {"fix_kind": "edit_issue", "summary": "s", "allow_paths_add": [" src/a.py "],
            "allow_paths_remove": ["src/b.py"]}
    p = parse(block(data), cfg)
    assert p.payload == {"allow_paths_add": ["src/a.py"], "allow_paths_remove": ["src/b.py"]}


@pytest.mark.parametrize(
    ("path", "match"),
    [
        ("/etc/passwd", "absolute"),
        ("src\\a.py", "absolute"),
        ("../a.py", "parent traversal"),
        ("src/../a.py", "parent traversal"),
        ("src/**", "glob"),
        ("**/a.py", "glob"),
        ("", "empty path"),
    ],
)
@pytest.mark.parametrize("field", ["allow_paths_add", "allow_paths_remove"])
def test_unsafe_paths_refused(cfg, field, path, match):
    with pytest.raises(ProposalError, match=match):
        parse(block({"fix_kind": "edit_issue", "summary": "s", field: [path]}), cfg)


def test_path_list_must_be_list_of_strings(cfg):
    with pytest.raises(ProposalError, match="list of strings"):
        parse(block({"fix_kind": "edit_issue", "summary": "s", "allow_paths_add": "a.py"}), cfg)
    with pytest.raises(ProposalError, match="list of strings"):
        parse(block({"fix_kind": "edit_issue", "summary": "s", "allow_paths_add": [1]}), cfg)


# --- other fix kinds -----------------------------------------------------------


def _step(cfg):
    return next(iter(cfg.steps))


def test_clean_env_accepted_and_refused(cfg):
    step = _step(cfg)
    ok = block({"fix_kind": "clean_env", "summary": "s", "steps": [" rm x "], "rerun_from": step})
    assert parse(ok, cfg).payload == {"steps": ["rm x"], "rerun_from": step}
    bad_step = block({"fix_kind": "clean_env", "summary": "s", "steps": ["a"], "rerun_from": "no-such-step"})
    with pytest.raises(ProposalError, match="rerun_from"):
        parse(bad_step, cfg)
    for steps in ([], ["a"] * 11, ["a", ""], "a"):
        data = {"fix_kind": "clean_env", "summary": "s", "steps": steps, "rerun_from": step}
        with pytest.raises(ProposalError, match="steps must contain"):
            parse(block(data), cfg)


def _fix_line(cfg, **over):
    data = {"fix_kind": "fix_line", "summary": "s", "title": " T ", "body": "text",
            "target_repo": sorted(cfg.supported_repos)[0], **over}
    return block(data)


def test_fix_line_leaves_exactly_one_marker(cfg):
    marker = f"<!-- issuesmith-diagnosis: {diagnosis_signature(RECORD)} -->"
    p = parse(_fix_line(cfg), cfg)
    assert p.payload["body"] == f"text\n{marker}" and p.payload["title"] == "T"
    again = parse(_fix_line(cfg, body=f"text\n{marker}\n"), cfg)
    assert again.payload["body"].count(marker) == 1


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"target_repo": "nobody/nothing"}, "supported_repos"),
        ({"title": " "}, "title"),
        ({"body": ""}, "body"),
    ],
)
def test_fix_line_refused(cfg, over, match):
    with pytest.raises(ProposalError, match=match):
        parse(_fix_line(cfg, **over), cfg)


def test_review_override_accepted_and_refused(cfg):
    step = _step(cfg)
    ok = block({"fix_kind": "review_override", "summary": "s", "assessment": " fine ", "resume_from": step})
    assert parse(ok, cfg).payload == {"assessment": "fine", "resume_from": step}
    for over, match in (({"assessment": ""}, "assessment"), ({"resume_from": "zzz"}, "resume_from")):
        data = {"fix_kind": "review_override", "summary": "s", "assessment": "a", "resume_from": step, **over}
        with pytest.raises(ProposalError, match=match):
            parse(block(data), cfg)


def test_diagnose_accepted_and_refused(cfg):
    ok = block({"fix_kind": "diagnose", "summary": "s", "unknowns": [" what "]})
    assert parse(ok, cfg).payload == {"unknowns": ["what"]}
    for unknowns in ([], None, ["a", ""], "a"):
        data = {"fix_kind": "diagnose", "summary": "s"}
        if unknowns is not None:
            data["unknowns"] = unknowns
        with pytest.raises(ProposalError, match="unknowns"):
            parse(block(data), cfg)
