"""Tests for lines/develop/repair.py (#3671 / #4276).

AC-3: repair step runs engine once, no self-recursion, empty violations → andon(broken).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop.repair import _outcome, _repair_facts, run


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )


def _ctx(**kwargs) -> StepContext:
    defaults = dict(issue_number='42', base_branch='main', handler_name='test', is_cross_repo='false', target_clone_path='', source='', workflow_name='issuesmith', repair_violations='- deps.unmerged: issue #99 not merged', repair_step_origin='p0', worktree_path='/tmp/wt', branch='feat/test-123')
    defaults.update(kwargs)
    return StepContext(**defaults)

def _step(template: str='repair.md') -> StepConfig:
    return StepConfig(module='issuesmith.lines.develop.repair', template=template)

def _configure_mock_get_config(mock_cfg, steps=None) -> None:
    mock_cfg.return_value.paths.template_dir = MagicMock()
    mock_cfg.return_value.paths.template_dir.__truediv__ = lambda s, o: '/tmp/repair.md'
    mock_cfg.return_value.steps = steps if steps is not None else {}

def test_repair_whitespace_only_violations_returns_andon_broken() -> None:
    ctx = _ctx(repair_violations='   \n  ')
    result = run(ctx, _step())
    assert result.status == 'andon'
    assert result.andon is not None
    assert result.andon.kind == 'broken'

def test_repair_no_template_returns_andon_broken() -> None:
    ctx = _ctx()
    result = run(ctx, StepConfig(module='issuesmith.lines.develop.repair'))
    assert result.status == 'andon'
    assert result.andon is not None
    assert result.andon.kind == 'broken'
    assert 'template' in result.andon.summary

def test_repair_engine_process_failed_returns_blocked_andon() -> None:
    """Refs sumipan/nexus#9128 — engine crash maps to engine.process_failed andon."""
    stdout = "timeout\nENGINE_STDERR_TAIL: boom\nENGINE_FAILURE: TIMEOUT\n"
    ctx = _ctx(repair_step_origin="p0")
    with patch(
        "issuesmith.lines.develop.repair.run_guarded_output",
        return_value=(1, stdout),
    ):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "engine.process_failed"
    assert "ENGINE_FAILURE: TIMEOUT" in result.andon.summary
    assert "ENGINE_STDERR_TAIL: boom" in result.andon.summary

def test_repair_active_env_returns_andon_broken(monkeypatch) -> None:
    monkeypatch.setenv('ISSUESMITH_REPAIR_ACTIVE', '1')
    ctx = _ctx()
    result = run(ctx, _step())
    assert result.status == 'andon'
    assert result.andon is not None
    assert result.andon.kind == 'broken'
    assert 're-entered' in result.andon.summary

def test_repair_restores_env_after_run_guarded(monkeypatch) -> None:
    monkeypatch.delenv('ISSUESMITH_REPAIR_ACTIVE', raising=False)
    ctx = _ctx()
    with patch('issuesmith.lines.develop.repair.run_guarded_output', return_value=(0, '')):
        with patch('issuesmith.lines.develop.repair.get_config') as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            run(ctx, _step())
    assert os.environ.get('ISSUESMITH_REPAIR_ACTIVE') is None

def test_repair_push_true_runs_git_push() -> None:
    from issuesmith.config import RepairConfig, StepConfig
    origin = StepConfig(module='issuesmith.lines.develop.repair', repair=RepairConfig(push=True))
    ctx = _ctx(repair_step_origin='p0')
    with patch('issuesmith.lines.develop.repair.run_guarded_output', return_value=(0, '')):
        with patch('issuesmith.lines.develop.repair.subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
            with patch('issuesmith.lines.develop.repair.get_config') as mock_cfg:
                _configure_mock_get_config(mock_cfg, steps={'p0': origin})
                result = run(ctx, _step())
    assert result.status == 'done'
    push_calls = [c for c in mock_run.call_args_list if c.args and c.args[0][:2] == ['git', 'push']]
    assert len(push_calls) == 1
    assert push_calls[0].args[0][:3] == ['git', 'push', 'origin']

def test_repair_push_failure_returns_andon_broken() -> None:
    from issuesmith.config import RepairConfig, StepConfig
    origin = StepConfig(module='issuesmith.lines.develop.repair', repair=RepairConfig(push=True))
    ctx = _ctx(repair_step_origin='p0')
    with patch('issuesmith.lines.develop.repair.run_guarded_output', return_value=(0, '')):
        with patch('issuesmith.lines.develop.repair.subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout='', stderr='denied')
            with patch('issuesmith.lines.develop.repair.get_config') as mock_cfg:
                _configure_mock_get_config(mock_cfg, steps={'p0': origin})
                result = run(ctx, _step())
    assert result.status == 'andon'
    assert result.andon is not None
    assert result.andon.kind == 'broken'
    assert 'repair push failed' in result.andon.summary

def test_repair_push_false_skips_git_push() -> None:
    from issuesmith.config import StepConfig
    origin = StepConfig(module='issuesmith.lines.develop.repair')
    ctx = _ctx(repair_step_origin='p0')
    with patch('issuesmith.lines.develop.repair.run_guarded_output', return_value=(0, '')):
        with patch('issuesmith.lines.develop.repair.subprocess.run') as mock_run:
            with patch('issuesmith.lines.develop.repair.get_config') as mock_cfg:
                _configure_mock_get_config(mock_cfg, steps={'p0': origin})
                result = run(ctx, _step())
    assert result.status == 'done'
    push_calls = [c for c in mock_run.call_args_list if c.args and c.args[0][:2] == ['git', 'push']]
    assert push_calls == []

def test_repair_propagates_retry_signal() -> None:
    from issuesmith.engine import RetryReason, RetrySignal
    ctx = _ctx()
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)
    with patch('issuesmith.lines.develop.repair.run_guarded_output', side_effect=sig):
        with patch('issuesmith.lines.develop.repair.get_config') as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            with pytest.raises(RetrySignal):
                run(ctx, _step())

def test_repair_failed_reply_block_triggers_decision_andon(tmp_path) -> None:
    """Refs #7553 AC7 — failed reply block code REPAIR maps to REPAIR_FAILED."""
    stdout = "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"
    ctx = _ctx(repair_step_origin="p1")
    with patch("issuesmith.lines.develop.repair.run_guarded_output", return_value=(1, stdout)):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "repair.gave_up"
    assert result.andon.options == ["split", "reject"]


def test_repair_gave_up_summary_omits_reply_fence_and_includes_reason() -> None:
    """Refs #9918 AC5 — gave_up summary uses body tail and block reason, not fence lines."""
    body_tail = "cannot fix without widening tests/outside.py"
    block_reason = "changes would exceed allow_paths"
    stdout = (
        f"{body_tail}\n"
        "```ghdag\n"
        "status: failed\n"
        f"code: REPAIR\nreason: {block_reason}\n"
        "```\n"
    )
    ctx = _ctx(repair_step_origin="p1")
    with patch(
        "issuesmith.lines.develop.repair.run_guarded_output",
        return_value=(1, stdout),
    ):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.andon is not None
    summary = result.andon.summary
    assert body_tail in summary
    assert block_reason in summary
    assert "```ghdag" not in summary
    assert "status: failed" not in summary


def test_repair_unreadable_reply_triggers_decision_andon() -> None:
    """Refs sumipan/issuesmith#8721 — unreadable repair reply maps to repair.gave_up."""
    stdout = (
        "reason: need edits outside allow_paths\n"
        "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"
        "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"
    )
    ctx = _ctx(repair_step_origin="p1")
    with patch(
        "issuesmith.lines.develop.repair.run_guarded_output",
        return_value=(1, stdout),
    ):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "repair.gave_up"
    assert result.andon.options == ["split", "reject"]


def test_repair_unreadable_summary_contains_tail_and_violation() -> None:
    """Refs sumipan/issuesmith#8721 — unreadable summary includes tail and violations."""
    tail = "need edits in tests/outside_allow_test.py"
    stdout = f"{tail}\n```ghdag\nstatus: failed\ncode: IMPL\n```\n"
    violation_summary = "- pr_scope.out_of_allow: tests/outside_allow_test.py"
    ctx = _ctx(
        repair_step_origin="p1",
        repair_violation_summary=violation_summary,
    )
    with patch(
        "issuesmith.lines.develop.repair.run_guarded_output",
        return_value=(1, stdout),
    ):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.andon is not None
    summary = result.andon.summary
    assert summary.startswith("repair reply unreadable in step p1")
    assert tail in summary
    assert violation_summary in summary
    assert len(summary) <= 600


def test_repair_failed_ignores_paths_in_llm_output(tmp_path) -> None:
    """Refs sumipan/issuesmith#8178 — widen options ignore paths only in LLM stdout."""
    pub = tmp_path / "tools" / "newspaper" / "publish.py"
    pub.parent.mkdir(parents=True)
    pub.write_text("# x\n", encoding="utf-8")
    stdout = (
        "reason: need changes in tools/newspaper/publish.py\n"
        "```ghdag\n"
        "status: failed\n"
        "code: REPAIR\n"
        "```\n"
    )
    ctx = _ctx(
        worktree_path=str(tmp_path),
        repair_step_origin="p1",
        allow_paths="- src/**\n",
        derived_allow_paths="",
        repair_widen_candidates="",
    )
    with patch("issuesmith.lines.develop.repair.run_guarded_output", return_value=(1, stdout)):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "decision"
    assert result.andon.options == ["split", "reject"]


def test_repair_failed_offers_widen_from_structured_candidates(tmp_path) -> None:
    """Refs sumipan/issuesmith#8178 — widen options come from repair_widen_candidates."""
    outside = tmp_path / "tools" / "newspaper" / "publish.py"
    outside.parent.mkdir(parents=True)
    outside.write_text("# x\n", encoding="utf-8")
    stdout = "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"
    ctx = _ctx(
        worktree_path=str(tmp_path),
        repair_step_origin="p1",
        allow_paths="- src/**\n",
        derived_allow_paths="",
        repair_widen_candidates="tools/newspaper/publish.py",
    )
    with patch("issuesmith.lines.develop.repair.run_guarded_output", return_value=(1, stdout)):
        with patch("issuesmith.lines.develop.repair.get_config") as mock_cfg:
            _configure_mock_get_config(mock_cfg)
            result = run(ctx, _step())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.options == [
        "widen:tools/newspaper/publish.py",
        "split",
        "reject",
    ]


def test_repair_widen_excludes_allowed_and_invalid_paths(tmp_path) -> None:
    allowed = tmp_path / 'src' / 'ok.py'
    allowed.parent.mkdir(parents=True)
    allowed.write_text('x', encoding='utf-8')
    ctx = _ctx(worktree_path=str(tmp_path), allow_paths='- src/**', derived_allow_paths='tests/**', repair_widen_candidates='src/ok.py\n/etc/passwd\nfoo/../bar.py')
    from issuesmith.lines.develop.repair import _decision_options

    options = _decision_options(ctx)
    assert options == ["split", "reject"]


def test_outcome_unreadable_with_clean_commit_is_done() -> None:
    """Refs sumipan/issuesmith#9200 — unreadable reply with a clean commit is success."""
    stdout = "garbled reply with no status\n"
    assert _outcome(1, stdout, head_advanced=True, dirty=False) == "done"


def test_outcome_unreadable_without_commit_stays_unreadable() -> None:
    """Refs sumipan/issuesmith#9200 — no commit keeps repair gave-up path."""
    stdout = "garbled reply with no status\n"
    assert _outcome(1, stdout, head_advanced=False, dirty=False) == "unreadable"


def test_outcome_unreadable_with_dirty_tree_stays_unreadable() -> None:
    """Refs sumipan/issuesmith#9200 — dirty tree after advance stays unreadable."""
    stdout = "garbled reply with no status\n"
    assert _outcome(1, stdout, head_advanced=True, dirty=True) == "unreadable"


def test_outcome_repair_failed_ignores_head() -> None:
    """Refs sumipan/issuesmith#9200 — explicit REPAIR_FAILED beats HEAD facts."""
    stdout = "```ghdag\nstatus: failed\ncode: REPAIR\n```\n"
    assert _outcome(1, stdout, head_advanced=True, dirty=False) == "gave_up"


def test_outcome_engine_failure_ignores_head() -> None:
    """Refs sumipan/issuesmith#9200 — ENGINE_FAILURE beats HEAD facts."""
    stdout = "ENGINE_FAILURE: TIMEOUT\n"
    assert _outcome(1, stdout, head_advanced=True, dirty=False) == "process_failed"


def test_repair_facts_wip_commit_counts_as_dirty(tmp_path: Path) -> None:
    """Refs sumipan/issuesmith#9200 — wip commits in range mark the tree dirty."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    pre_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "n1.txt").write_text("1\n", encoding="utf-8")
    _git(repo, "add", "n1.txt")
    _git(repo, "commit", "-m", "normal fix")
    (repo / "n2.txt").write_text("2\n", encoding="utf-8")
    _git(repo, "add", "n2.txt")
    _git(repo, "commit", "-m", "wip\n\nIssuesmith-Wip: true\n")
    assert _repair_facts(str(repo), pre_head) == (True, True)


def test_repair_facts_unreadable_head_is_not_advanced() -> None:
    """Refs sumipan/issuesmith#9200 — missing pre_head yields no advance."""
    assert _repair_facts("/any/path", "") == (False, False)
