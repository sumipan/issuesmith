"""``ReviewGate.check``, ``build_review_gate`` and ``previous_findings``.

Covered: the pass path (comment and ticked acceptance criteria), failed replies,
engine errors, the revert of branch changes made during review (local and
``origin``), the pull-request tier line, and gate construction.

Only process boundaries are faked: the forge is the local one under ``tmp_path``,
LLM replies come from ``scripted_replies``, and where the review must change the
worktree or fail, an ``sh`` stand-in named after the engine CLI is first on
``PATH``. Worktrees are real git repositories with a bare ``origin``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith.config import get_config, reset_config_cache
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count
from issuesmith.gates import GateBuildContext, GateBuildError
from issuesmith.gates.review import (
    ReviewGate,
    build_review_gate,
    previous_findings,
)

_PASS = "REVIEW_PASS"
_FAILED = "REVIEW_FAILED"
_BRANCH = "feat/work"
_REVIEW_CFG = {
    "role": "review",
    "template": "review.md",
    "success_status": _PASS,
    "failure_status": _FAILED,
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _block(status: str) -> str:
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


def _failed_block(*problems: str) -> str:
    items = "".join(f"  - '{p}'\n" for p in problems)
    return f"```ghdag\nstatus: failed\ncode: REVIEW\nproblems:\n{items}```\n"


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, use_local_forge):
    data = yaml.safe_load(tmp_config.read_text())
    root = tmp_path
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(root / "state" / "q.jsonl"),
        "queue_state": str(root / "state" / "s.json"),
        "queue_lock": str(root / "state" / "q.lock"),
        "metrics": str(root / "state" / "metrics.jsonl"),
        "quota_state": str(root / "state" / "quota.json"),
        "engine_state": str(root / "state" / "engine.yaml"),
        "worktrees_dir": str(root / "worktrees"),
        "template_dir": str(root / "tpl"),
    }
    data["steps"] = {
        "review": {"module": "x.y", "requires": ["review"], "review": _REVIEW_CFG},
        "review_pr": {
            "module": "x.y",
            "requires": ["review"],
            "review": _REVIEW_CFG,
            "tier": {"kind": "pr_diff"},
        },
        "plain": {"module": "x.y", "requires": []},
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {"module": "x.y"})
    tmp_config.write_text(yaml.safe_dump(data))
    (root / "tpl").mkdir()
    (root / "tpl" / "review.md").write_text("review the change\n")
    use_local_forge(root / "forge")
    reset_config_cache()
    yield root
    reset_config_cache()


@pytest.fixture
def work(env) -> Path:
    """Worktree on ``feat/work`` pushed to a bare ``origin`` that also has ``main``."""
    origin = env / "origin.git"
    path = env / "target"
    path.mkdir()
    _git(env, "init", "-q", "--bare", str(origin))
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / ".issuesmith").mkdir()
    (path / ".issuesmith" / "checks.yaml").write_text("{}\n")
    (path / "tracked.txt").write_text("one\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    _git(path, "remote", "add", "origin", str(origin))
    _git(path, "push", "-q", "origin", "main")
    _git(path, "checkout", "-q", "-b", _BRANCH)
    (path / "feature.txt").write_text("a\nb\nc\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "feature")
    _git(path, "push", "-q", "origin", _BRANCH)
    _git(path, "fetch", "-q", "origin")
    return path


def _gate(step: str, work: Path, **variables: str) -> ReviewGate:
    cfg = get_config().steps[step]
    return ReviewGate(
        cfg.review, step, work, variables, tier_cfg=cfg.tier, base_branch="main"
    )


def _check(gate: ReviewGate, reply: str, body: str = "body") -> list[Violation]:
    with engine.scripted_replies({"review:review.md": reply}):
        return gate.check(body, [])


def _ac_body(env: Path) -> str:
    heading = get_config().sections["acceptance_criteria"]
    return (
        "## Background\n- [ ] not an AC\n\n"
        f"## {heading}\n- [ ] first\n  - [ ] nested\n- [x] done\n\n"
        "## Notes\n- [ ] also not an AC\n"
    )


def _issue_body(number: int) -> str:
    return str(get_forge().issue_get(number, fields=["body"])["body"])


def _comments(number: int) -> list[str]:
    return [c["body"] for c in get_forge().get_issue_comments(number)]


def _stub_engine(env: Path, monkeypatch, script: str, reply: str = "") -> None:
    """``sh`` stand-in for the review role's engine CLI; prints *reply* as stream-json."""
    cli = ENGINE_SPECS[engine.resolve("review").engine].cli
    bindir = env / "bin"
    bindir.mkdir()
    (env / "reply.json").write_text(
        json.dumps({"type": "result", "result": reply}) + "\n"
    )
    stub = bindir / cli
    stub.write_text(f"#!/bin/sh\n{script}\ncat '{env}/reply.json'\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


# 1-3: pass path


def test_pass_posts_comment_and_ticks_open_boxes(env, work):
    issue = get_forge().issue_create("t", _ac_body(env))

    violations = _check(_gate("review", work, issue_number=str(issue)), _block(_PASS))

    assert violations == []
    assert _comments(issue) == [
        get_config().language.message("review.passed", step="review")
    ]
    assert "[ ]" not in _issue_body(issue).split("## Notes")[0].split("\n\n", 1)[1]


def test_rereview_pass_comment_carries_previous_findings(env, work):
    issue = get_forge().issue_create("t", _ac_body(env))
    gate = _gate(
        "review", work, issue_number=str(issue), previous_findings="- fix the thing"
    )

    assert _check(gate, _block(_PASS)) == []

    [comment] = _comments(issue)
    assert comment == get_config().language.message(
        "review.passed_rereview", step="review", findings="- fix the thing"
    )
    assert "- fix the thing" in comment


def test_only_acceptance_criteria_boxes_are_ticked(env, work):
    body = _ac_body(env)
    issue = get_forge().issue_create("t", body)

    _check(_gate("review", work, issue_number=str(issue)), _block(_PASS))

    heading = get_config().sections["acceptance_criteria"]
    assert _issue_body(issue) == (
        "## Background\n- [ ] not an AC\n\n"
        f"## {heading}\n- [x] first\n  - [x] nested\n- [x] done\n\n"
        "## Notes\n- [ ] also not an AC\n"
    )


def test_star_and_h3_boxes_are_ticked(env, work):
    heading = get_config().sections["acceptance_criteria"]
    body = (
        "## Background\n- [ ] not an AC\n\n"
        f"## {heading}\n* [ ] star\n\n### sub\n\n- [ ] below\n- [x] kept\n\n"
        "## Notes\n* [ ] also not an AC\n"
    )
    issue = get_forge().issue_create("t", body)

    _check(_gate("review", work, issue_number=str(issue)), _block(_PASS))

    assert _issue_body(issue) == (
        "## Background\n- [ ] not an AC\n\n"
        f"## {heading}\n* [x] star\n\n### sub\n\n- [x] below\n- [x] kept\n\n"
        "## Notes\n* [ ] also not an AC\n"
    )
    assert get_unchecked_count(_issue_body(issue)) == 0


def test_pass_without_open_acceptance_boxes_leaves_body_alone(env, work):
    heading = get_config().sections["acceptance_criteria"]
    body = f"## {heading}\n- [x] done\n\n## Notes\n- [ ] other\n"
    issue = get_forge().issue_create("t", body)

    assert _check(_gate("review", work, issue_number=str(issue)), _block(_PASS)) == []

    assert _issue_body(issue) == body
    assert len(_comments(issue)) == 1


# 4-5: failures


def test_failed_reply_gives_one_violation_per_problem(env, work):
    gate = _gate("review", work, issue_number="1")

    violations = _check(gate, _failed_block("a.py: missing check", "b.py: wrong name"))

    assert [(v.rule_id, v.message) for v in violations] == [
        ("review.review", "a.py: missing check"),
        ("review.review", "b.py: wrong name"),
    ]
    assert all(v.severity == "fail" for v in violations)


def test_failed_reply_without_problems_is_reply_invalid(env, work):
    violations = _check(_gate("review", work, issue_number="1"), _block(_FAILED))

    assert [v.rule_id for v in violations] == ["review.review.reply_invalid"]


@pytest.mark.parametrize(
    "reply",
    ["no reply block at all\n", "```ghdag\nstatus: bogus\n```\n"],
    ids=["no-block", "invalid-block"],
)
def test_unusable_reply_is_engine_error(env, work, reply):
    violations = _check(_gate("review", work, issue_number="1"), reply)

    assert [v.rule_id for v in violations] == ["review.review.engine_error"]
    assert violations[0].message


def test_engine_process_failure_is_engine_error(env, work, monkeypatch):
    cli = ENGINE_SPECS[engine.resolve("review").engine].cli
    (env / "bin").mkdir()
    stub = env / "bin" / cli
    stub.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{env / 'bin'}{os.pathsep}{os.environ['PATH']}")

    violations = _gate("review", work, issue_number="1").check("body", [])

    assert [v.rule_id for v in violations] == ["review.review.engine_error"]
    assert _cause_and_options(violations)[0] == "transient"
    assert _cause_and_options(violations)[1][0] == "resume_from_review"


def _cause_and_options(violations):
    from issuesmith.andon import AndonRecord, classify_cause
    from issuesmith.ops.dispatch import _build_andon_options

    andon = AndonRecord(
        id="a", kind="broken", issue=1, step="review", summary="x",
        facts={"rule_ids": [v.rule_id for v in violations], "failed_step": "review"},
    )
    return classify_cause(andon), _build_andon_options(violations, "review")


def test_unavailable_model_is_model_unavailable(env, work, monkeypatch):
    selection = engine.resolve("review")
    cli = ENGINE_SPECS[selection.engine].cli
    (env / "bin").mkdir()
    stub = env / "bin" / cli
    stub.write_text(
        "#!/bin/sh\necho \"There's an issue with the selected model (gone-model)."
        " It may not exist\" >&2\nexit 1\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{env / 'bin'}{os.pathsep}{os.environ['PATH']}")

    violations = _gate("review", work, issue_number="1").check("body", [])

    [v] = violations
    assert v.rule_id == "review.review.model_unavailable"
    assert selection.engine in v.message and selection.model in v.message
    assert "engines.review" in v.message
    cause, options = _cause_and_options(violations)
    assert cause == "line_defect"
    assert not options[0].startswith("resume_from_review")


# 6-8: branch changes during review


def test_tracked_file_change_is_reverted_and_reported(env, work, monkeypatch):
    pre = _git(work, "rev-parse", "HEAD")
    _stub_engine(env, monkeypatch, "echo extra >> feature.txt", _block(_PASS))
    issue = get_forge().issue_create("t", _ac_body(env))
    gate = _gate("review", work, issue_number=str(issue), branch=_BRANCH)

    violations = gate.check("body", [])

    assert (work / "feature.txt").read_text() == "a\nb\nc\n"
    assert _git(work, "status", "--porcelain") == ""
    assert gate.reverted is not None
    assert (gate.reverted.pre, gate.reverted.post) == (pre, pre)
    assert gate.reverted.verdict == "pass"
    assert gate.reverted.remote_reverted is False
    [v] = violations
    assert v.rule_id == "review.review"
    assert "+extra" in v.message
    assert _comments(issue) == []


def test_head_change_after_failed_reply_reports_failure_verdict(env, work, monkeypatch):
    pre = _git(work, "rev-parse", "HEAD")
    script = "echo more >> feature.txt; git commit -qam extra"
    _stub_engine(env, monkeypatch, script, _failed_block("x.py: broken"))
    gate = _gate("review", work, issue_number="1", branch="")

    violations = gate.check("body", [])

    assert _git(work, "rev-parse", "HEAD") == pre
    assert gate.reverted is not None
    assert gate.reverted.verdict == "fail"
    assert gate.reverted.post != pre
    assert [(v.rule_id, v.message) for v in violations] == [
        ("review.review", "x.py: broken")
    ]


def test_pushed_review_commit_is_forced_back_on_origin(env, work, monkeypatch):
    pre = _git(work, "rev-parse", "HEAD")
    script = (
        "echo more >> feature.txt; git commit -qam extra; "
        f"git push -q origin HEAD:refs/heads/{_BRANCH}"
    )
    _stub_engine(env, monkeypatch, script, _block(_PASS))
    gate = _gate("review", work, issue_number="1", branch=_BRANCH)

    violations = gate.check("body", [])

    assert gate.reverted is not None
    assert gate.reverted.remote_reverted is True
    assert gate.reverted.post != pre
    assert _git(work, "rev-parse", "HEAD") == pre
    assert _git(work, "ls-remote", "origin", f"refs/heads/{_BRANCH}").split()[0] == pre
    assert [v.rule_id for v in violations] == ["review.review"]


def test_origin_at_third_commit_is_left_alone_and_revert_failed(
    env, work, monkeypatch
):
    pre = _git(work, "rev-parse", "HEAD")
    script = (
        "echo one >> feature.txt; git commit -qam first; "
        "echo two >> feature.txt; git commit -qam second; "
        f"git push -q origin HEAD:refs/heads/{_BRANCH}; git reset -q --hard HEAD~1"
    )
    _stub_engine(env, monkeypatch, script, _block(_PASS))
    gate = _gate("review", work, issue_number="1", branch=_BRANCH)

    violations = gate.check("body", [])

    remote = _git(work, "ls-remote", "origin", f"refs/heads/{_BRANCH}").split()[0]
    assert remote not in (pre, gate.reverted.post)
    assert gate.reverted.remote_reverted is False
    assert _git(work, "rev-parse", "HEAD") == pre
    assert [v.rule_id for v in violations] == [
        "review.review",
        "review.review.revert_failed",
    ]


def test_branch_change_diff_is_cut_after_200_lines(env, work, monkeypatch):
    _stub_engine(
        env, monkeypatch, "seq 1 400 | sed 's/^/line /' >> feature.txt", _block(_PASS)
    )
    gate = _gate("review", work, issue_number="1")

    [v] = gate.check("body", [])

    diff = v.message.split("Apply it in repair if it is correct:\n", 1)[1]
    assert diff.endswith("\n... (truncated)")
    assert len(diff.splitlines()) == 201
    assert "line 400" not in diff


def test_short_branch_change_diff_is_not_marked_truncated(env, work, monkeypatch):
    _stub_engine(env, monkeypatch, "echo extra >> feature.txt", _block(_PASS))

    [v] = _gate("review", work, issue_number="1").check("body", [])

    assert "truncated" not in v.message


# 9: missing issue number


@pytest.mark.parametrize("number", [None, "", "abc", "0", "-3"])
def test_pass_without_valid_issue_number_is_write_failed(env, work, number):
    variables = {} if number is None else {"issue_number": number}

    violations = _check(_gate("review", work, **variables), _block(_PASS))

    assert [v.rule_id for v in violations] == ["review.review.write_failed"]
    assert "issue_number" in violations[0].message


def test_pass_with_unknown_issue_is_write_failed(env, work):
    violations = _check(_gate("review", work, issue_number="999"), _block(_PASS))

    assert [v.rule_id for v in violations] == ["review.review.write_failed"]


# 10: tier line


def test_pr_diff_tier_line_counts_diff_against_origin_base(env, work, capsys):
    gate = _gate("review_pr", work, issue_number="1")
    body = "## {}\n- [ ] a\n- [ ] b\n".format(
        get_config().sections["acceptance_criteria"]
    )

    _check(gate, _failed_block("x"), body)

    err = capsys.readouterr().err
    assert "step=review_pr tier=heavy diff_lines=3 unchecked_ac=2" in err
    assert "diff_fallback" not in err


def test_pr_diff_tier_line_marks_fallback_without_origin_base(env, work, capsys):
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")
    gate = _gate("review_pr", work, issue_number="1")

    _check(gate, _failed_block("x"))

    err = capsys.readouterr().err
    assert "tier=heavy" in err
    assert "unchecked_ac=0" in err
    assert "diff_fallback=diff_failed" in err


def test_step_without_tier_prints_no_tier_line(env, work, capsys):
    _check(_gate("review", work, issue_number="1"), _failed_block("x"))

    assert "tier=" not in capsys.readouterr().err


# 11: build_review_gate


def _ctx(worktree, step_id, issue: str = "1") -> GateBuildContext:
    return GateBuildContext(
        worktree_path=worktree,
        allow_paths=[],
        base_branch="main",
        step_id=step_id,
        variables={"issue_number": issue},
    )


@pytest.mark.parametrize(
    ("use_worktree", "step_id"),
    [(False, "review"), (True, ""), (True, "missing"), (True, "plain")],
    ids=["no-worktree", "no-step-id", "unknown-step", "step-without-review"],
)
def test_build_review_gate_rejects_incomplete_context(
    env, work, use_worktree, step_id
):
    with pytest.raises(GateBuildError):
        build_review_gate(_ctx(work if use_worktree else None, step_id))


def test_build_review_gate_returns_a_working_gate(env, work):
    issue = get_forge().issue_create("t", "body")
    gate = build_review_gate(_ctx(work, "review", str(issue)))

    assert isinstance(gate, ReviewGate)
    assert _check(gate, _block(_PASS)) == []
    assert len(_comments(issue)) == 1


# 12: previous_findings


def _v(rule_id: str, message: str) -> Violation:
    return Violation(
        rule_id=rule_id,
        severity="fail",
        message=message,
        location=None,
        auto_fixable=False,
        fix_hint=message,
    )


def test_previous_findings_keeps_only_exact_step_rule():
    violations = [
        _v("review.review", "first"),
        _v("review.review.engine_error", "engine"),
        _v("review.other", "other step"),
        _v("lint.review", "lint"),
        _v("review.review", "second"),
    ]

    assert previous_findings(violations, "review") == "- first\n- second"
    assert previous_findings([], "review") == ""


# 8: problems items are read literally


def _raw_failed(*item_lines: str) -> str:
    body = "".join(f"{line}\n" for line in item_lines)
    return f"```ghdag\nstatus: failed\ncode: REVIEW\nproblems:\n{body}```\n"


@pytest.mark.parametrize(
    "text",
    [
        "step 7, the grep for Issue #123 criterion 3 is wrong",
        "a.py: missing: add it",
        "it's broken in a.py",
        'the "x" value is wrong',
    ],
)
def test_unquoted_one_line_item_keeps_whole_text(env, work, text):
    violations = _check(
        _gate("review", work, issue_number="1"), _raw_failed(f"  - {text}")
    )

    assert [(v.rule_id, v.message) for v in violations] == [("review.review", text)]


@pytest.mark.parametrize(
    ("item", "value"),
    [
        ("  - 'a #b: c'", "a #b: c"),
        ("  - 'it''s #1: x'", "it's #1: x"),
        ('  - "a #b: c"', "a #b: c"),
        ("  - |\n    a #b: c", "a #b: c\n"),
    ],
)
def test_quoted_and_block_items_match_yaml_safe_load(env, work, item, value):
    assert yaml.safe_load(f"problems:\n{item}\n")["problems"] == [value]

    violations = _check(_gate("review", work, issue_number="1"), _raw_failed(item))

    assert [v.message for v in violations] == [value.strip()]


def test_item_continued_on_next_line_is_an_engine_error(env, work):
    reply = _raw_failed("  - first part", "    second part")

    violations = _check(_gate("review", work, issue_number="1"), reply)

    assert [v.rule_id for v in violations] == ["review.review.engine_error"]
    assert "continues on the next line" in violations[0].message


def test_bundled_review_prompt_quotes_problems_items():
    path = (
        Path(__file__).resolve().parent.parent
        / "src/issuesmith/lines/develop/files/workflows/develop/prompts/review.md"
    )
    text = path.read_text(encoding="utf-8")
    failed = text.split("On fail", 1)[1]
    block = failed.split("```ghdag\n", 1)[1].split("```", 1)[0]
    items = [
        ln.strip()[2:]
        for ln in block.splitlines()
        if ln.startswith("  - ")
    ]

    assert items
    assert all(i[0] in "'\"|" for i in items)
    assert "single quotes" in text
