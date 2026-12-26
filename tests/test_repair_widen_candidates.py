"""repair.gave_up carries the files the reply names as facts."""
from __future__ import annotations

import os

import pytest

from issuesmith import env
from issuesmith.andon import AndonRecord, from_comment, to_comment
from issuesmith.config import StepConfig, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import repair

FAILED = "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"


@pytest.fixture(autouse=True)
def _config(monkeypatch, pytestconfig, tmp_path):
    for name in list(os.environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(bundled.read_text())
    monkeypatch.setenv(env.CONFIG, str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


def _ctx(tmp_path, **kw) -> StepContext:
    base = dict(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(tmp_path),
        source="t",
        workflow_name="w",
        repair_violations="- verify.tests: failing test outside scope",
        repair_step_origin="verify",
        allow_paths="- src/*.py",
        worktree_path=str(tmp_path),
    )
    base.update(kw)
    return StepContext(**base)


def _run(monkeypatch, tmp_path, stdout, rc=1, **kw):
    monkeypatch.setattr(repair, "run_guarded_output", lambda *a, **k: (rc, stdout))
    monkeypatch.setattr(repair, "_restore_history", lambda *a, **k: None)
    monkeypatch.setattr(repair, "ensure_base_included", lambda *a, **k: None)
    monkeypatch.setattr(repair, "get_forge", lambda: None)
    monkeypatch.setattr(repair, "_pre_head", lambda *_a: "")
    result = repair.run(_ctx(tmp_path, **kw), StepConfig(template="repair.md"))
    assert result.status == "andon"
    assert result.andon.rule_id == "repair.gave_up"
    return result.andon


def test_widen_lines_become_fact_and_roundtrip(monkeypatch, tmp_path):
    stdout = "Need more files.\nwiden: tests/test_b.py\n  widen: `tests/test_a.py`\n" + FAILED
    andon = _run(monkeypatch, tmp_path, stdout)
    assert andon.facts["repair_widen_candidates"] == ["tests/test_a.py", "tests/test_b.py"]
    assert "widen:tests/test_a.py,tests/test_b.py" in andon.options
    record = AndonRecord(
        id="issuesmith:1:repair:0",
        kind=andon.kind,
        issue=1,
        step="repair",
        rule_id=andon.rule_id,
        summary=andon.summary,
        options=list(andon.options),
        facts=dict(andon.facts),
    )
    parsed = from_comment(to_comment(record))
    assert parsed.facts["repair_widen_candidates"] == ["tests/test_a.py", "tests/test_b.py"]


def test_prose_is_not_parsed(monkeypatch, tmp_path):
    stdout = (
        "I would need to change tests/test_c.py.\n"
        "widen: tests/test_d.py extra\n"
        "widen: tests/test_e.py\n" + FAILED
    )
    andon = _run(monkeypatch, tmp_path, stdout)
    assert andon.facts["repair_widen_candidates"] == ["tests/test_e.py"]


def test_unreadable_reply_is_not_parsed(monkeypatch, tmp_path):
    andon = _run(monkeypatch, tmp_path, "widen: tests/test_a.py\nno reply block\n")
    assert andon.facts["repair_widen_candidates"] == []
    assert not any(o.startswith("widen:") for o in andon.options)


def test_unreadable_reply_keeps_context_candidates(monkeypatch, tmp_path):
    andon = _run(
        monkeypatch,
        tmp_path,
        "widen: tests/test_a.py\n",
        repair_widen_candidates="tests/test_z.py\n",
    )
    assert andon.facts["repair_widen_candidates"] == ["tests/test_z.py"]


def test_allowed_paths_dropped_and_odd_entries_kept(monkeypatch, tmp_path):
    (tmp_path / "pkg").mkdir()
    stdout = (
        "widen: src/ok.py\nwiden: README.md\nwiden: src/*.py\nwiden: pkg\n"
        "widen: tests/new.py\n" + FAILED
    )
    andon = _run(monkeypatch, tmp_path, stdout, allow_paths="- src/ok.py\n- lib/*.py")
    cands = andon.facts["repair_widen_candidates"]
    assert "src/ok.py" not in cands
    assert {"src/*.py", "README.md", "pkg/", "tests/new.py"} <= set(cands)


def test_option_leaves_out_unsafe_entries(tmp_path):
    ctx = _ctx(tmp_path)
    opts = repair._decision_options(
        ctx, ["/abs/x.py", "a/../b.py", "a,b.py", "ok.py", "README.md", "d/"]
    )
    assert opts[0] == "widen:ok.py,README.md,d/"


def test_no_widen_option_without_safe_candidates(tmp_path):
    opts = repair._decision_options(_ctx(tmp_path), ["/abs/x.py"])
    assert not any(o.startswith("widen:") for o in opts)


def _git_repo(path):
    import subprocess

    def git(*a):
        subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (path / "tests").mkdir()
    (path / "tests" / "test_a.py").write_text("x = 1\n")
    (path / ".gitignore").write_text("*.log\n")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    (path / ".coverage").write_text("data")


def test_untracked_candidate_is_dropped_next_to_tracked_reply_path(monkeypatch, tmp_path):
    _git_repo(tmp_path)
    andon = _run(
        monkeypatch, tmp_path, FAILED + "widen: tests/test_a.py\n",
        repair_widen_candidates=".coverage",
    )
    assert andon.facts["repair_widen_candidates"] == ["tests/test_a.py"]


def test_only_untracked_candidate_leaves_no_widen_option(monkeypatch, tmp_path):
    _git_repo(tmp_path)
    andon = _run(monkeypatch, tmp_path, FAILED, repair_widen_candidates=".coverage")
    assert andon.facts["repair_widen_candidates"] == []
    assert not any(o.startswith("widen:") for o in andon.options)


def test_ignored_candidate_is_dropped_whether_it_exists_or_not(monkeypatch, tmp_path):
    _git_repo(tmp_path)
    (tmp_path / "run.log").write_text("x")
    andon = _run(
        monkeypatch, tmp_path, FAILED + "widen: other.log\n",
        repair_widen_candidates="run.log",
    )
    assert andon.facts["repair_widen_candidates"] == []


def test_missing_reply_path_stays_a_candidate(monkeypatch, tmp_path):
    _git_repo(tmp_path)
    andon = _run(monkeypatch, tmp_path, FAILED + "widen: tests/test_new.py\n")
    assert andon.facts["repair_widen_candidates"] == ["tests/test_new.py"]


def test_base_failures_become_fact(monkeypatch, tmp_path):
    andon = _run(monkeypatch, tmp_path, FAILED, repair_base_failures="t::a\nt::b\n")
    assert andon.facts["base_failure_test_ids"] == ["t::a", "t::b"]


def test_no_base_failures_adds_no_fact(monkeypatch, tmp_path):
    andon = _run(monkeypatch, tmp_path, FAILED)
    assert "base_failure_test_ids" not in andon.facts
