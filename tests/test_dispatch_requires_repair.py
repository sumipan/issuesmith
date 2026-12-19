"""dispatch requires: repair loop guards and round limits."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.contract import Andon
from issuesmith.gate_registry import Violation
from tests import _requires_helpers as _helpers
from tests._requires_helpers import (
    RepairStepBoundary,
    _fail_gate,
    _make_ctx,
    _raised_andons,
    _RecordingForge,
    _v,
    stand_in_repair_step,
)

nexus_config = _helpers.nexus_config

pytestmark = pytest.mark.usefixtures("nexus_config")


class TestDispatchMaxRepairs:
    """AC-4: max_repairs exceeded → andon(decision) with fix_hints as options."""

    def test_max_repairs_exceeded_raises_andon_decision(self):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("tests",))
        gate = _fail_gate(rule_id="tests.pytest_failure", auto_fixable=False)

        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"tests": gate}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                with stand_in_repair_step():
                    rc = map_step_result(
                        StepResult(status="done", markers=["IMPL_DONE"]),
                        step_id="p2",
                        context=_make_ctx(),
                        step_cfg=cfg,
                        _repair_count=3,
                    )
        assert rc == 1
        raised = _raised_andons(forge)[0]
        assert raised.kind == "decision"


class TestDispatchRetryNotCounted:
    """AC-7: engine retry (RetrySignal) does not increment repair_count."""

    def test_retry_signal_from_repair_step_not_counted(self):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.engine import RetryReason, RetrySignal
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("tests",))
        gate = MagicMock()
        # First call fails, second passes (repair would fix it)
        gate.check.side_effect = [
            [_v(rule_id="tests.fail", auto_fixable=False)],
            [],
        ]

        sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)

        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"tests": gate}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                # repair step raises RetrySignal (quota)
                with stand_in_repair_step(side_effect=sig):
                    with pytest.raises(RetrySignal):
                        map_step_result(
                            StepResult(status="done", markers=["IMPL_DONE"]),
                            step_id="p2",
                            context=_make_ctx(),
                            step_cfg=cfg,
                        )


# ---------------------------------------------------------------------------
# AC-3b: repair step recursion guard and requires-skip
# ---------------------------------------------------------------------------


class TestDispatchRepairGuards:
    """AC-3b: ISSUESMITH_REPAIR_ACTIVE prevents re-entry; repair step skips requires."""


    def test_dispatch_main_repair_active_produces_andon(self):
        import os

        from issuesmith.ops.dispatch import main

        with patch.dict(os.environ, {"ISSUESMITH_REPAIR_ACTIVE": "1"}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                rc = main(["repair", "issue_number=42", "workflow_name=issuesmith"])
        assert rc == 1
        andon_arg = _raised_andons(forge)[0]
        assert andon_arg is not None
        assert andon_arg.kind == "broken"
        assert "re-entered" in andon_arg.summary

    def test_bash_fallback_runs_with_repair_active_env(self, monkeypatch):
        import os

        from issuesmith.ops.dispatch import _run_repair_step

        monkeypatch.delenv("ISSUESMITH_REPAIR_ACTIVE", raising=False)
        seen: list[str | None] = []

        def _fake_bash(step_id, ctx):
            seen.append(os.environ.get("ISSUESMITH_REPAIR_ACTIVE"))
            return 0

        v = Violation(
            rule_id="deps.unmerged", severity="fail", message="x",
            location=None, auto_fixable=False, fix_hint="",
        )
        with patch("issuesmith.ops.dispatch._try_python_step", return_value=None):
            with patch("issuesmith.ops.dispatch._run_bash_step", side_effect=_fake_bash):
                rc = _run_repair_step([v], "p0", _make_ctx())
        assert rc is None
        assert seen == ["1"]
        assert os.environ.get("ISSUESMITH_REPAIR_ACTIVE") is None


class TestAutoFixRoundLimit:
    """A gate that keeps failing after a successful fix() must not loop until the task timeout."""

    def test_auto_fixable_violation_recurring_is_waived_after_limit(self, capsys):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import _MAX_AUTO_FIX_ROUNDS, map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("base_freshness",))
        gate = MagicMock()
        # behind_base every time: the base branch moves between evaluations
        gate.check.side_effect = lambda body, labels: [_v(rule_id="base_freshness.behind_base", auto_fixable=True)]
        gate.fix.side_effect = lambda inp: inp

        repair = RepairStepBoundary()
        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"base_freshness": gate}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                with stand_in_repair_step(repair):
                    rc = map_step_result(
                        StepResult(status="done", markers=["IMPL_DONE"]),
                        step_id="p1",
                        context=_make_ctx(),
                        step_cfg=cfg,
                    )
        out = capsys.readouterr().out
        assert rc == 0
        assert gate.fix.call_count == _MAX_AUTO_FIX_ROUNDS
        assert "auto-fix round limit" in out and "base_freshness.behind_base" in out
        from ghdag.dag import parse_reply_block

        block = parse_reply_block(out)
        assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"
        assert repair.launches == []
        import json

        from issuesmith.config import get_config

        metrics_path = get_config().paths.metrics
        waived_rows = [
            json.loads(line)
            for line in metrics_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
            and json.loads(line).get("event") == "requires_waived"
        ]
        assert len(waived_rows) == 1
        assert waived_rows[0]["rule_ids"] == ["base_freshness.behind_base"]
        assert (
            waived_rows[0]["violations"][0]["message"]
            == gate.check("", [])[0].message
        )

    def test_lint_fix_without_effect_goes_to_repair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        """Refs #10366 AC4 — ineffective lint fix routes to repair, not waived."""
        from issuesmith.config import StepConfig
        from issuesmith.gates.command import CommandLintGate
        from issuesmith.ops.dispatch import run_requires_loop
        from tests.test_command_gates import (
            _install_script,
            _load_config,
            _prefix_path,
            _setup_repo,
        )

        _origin, clone = _setup_repo(tmp_path)
        tools = _install_script(
            tmp_path,
            "lint.sh",
            """\
            #!/bin/sh
            cat state.txt
            exit 1
            """,
        )
        _install_script(
            tmp_path,
            "fix.sh",
            """\
            #!/bin/sh
            echo after-fix > state.txt
            exit 0
            """,
        )
        (clone / "state.txt").write_text("before-fix\n", encoding="utf-8")
        _load_config(tmp_path, monkeypatch)
        _prefix_path(tools, monkeypatch)
        gate = CommandLintGate(
            clone,
            [str(tools / "lint.sh")],
            [str(tools / "fix.sh")],
        )
        cfg = StepConfig(module="issuesmith.steps.test", requires=("lint",))
        ctx = {**_make_ctx(), "worktree_path": str(clone)}
        repair = RepairStepBoundary()
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"lint": gate},
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(repair, andon=Andon(kind="blocked")),
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "p1", ctx)
        out = capsys.readouterr().out
        assert rc not in (0, None)
        assert len(repair.launches) == 1
        assert "waiving:" not in out

    def test_non_waivable_auto_fixable_at_limit_goes_to_repair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        """Refs #10366 AC5 — recurring lint fix hits cap then repair, no waiver."""
        import json

        from issuesmith.config import StepConfig, get_config
        from issuesmith.gates.command import CommandLintGate
        from issuesmith.ops.dispatch import run_requires_loop
        from tests.test_command_gates import (
            _install_script,
            _load_config,
            _prefix_path,
            _setup_repo,
        )

        _origin, clone = _setup_repo(tmp_path)
        tools = _install_script(
            tmp_path,
            "lint.sh",
            """\
            #!/bin/sh
            if [ -f .fixed ]; then
              rm -f .fixed
              exit 0
            fi
            echo broken
            exit 1
            """,
        )
        _install_script(
            tmp_path,
            "fix.sh",
            """\
            #!/bin/sh
            touch .fixed
            exit 0
            """,
        )
        _load_config(tmp_path, monkeypatch)
        _prefix_path(tools, monkeypatch)
        gate = CommandLintGate(
            clone,
            [str(tools / "lint.sh")],
            [str(tools / "fix.sh")],
        )
        cfg = StepConfig(module="issuesmith.steps.test", requires=("lint",))
        ctx = {**_make_ctx(), "worktree_path": str(clone)}
        repair = RepairStepBoundary()
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"lint": gate},
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(repair, andon=Andon(kind="blocked")),
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "p1", ctx)
        out = capsys.readouterr().out
        assert rc not in (0, None)
        assert len(repair.launches) == 1
        assert "waiving:" not in out
        metrics_path = get_config().paths.metrics
        if metrics_path.exists():
            for line in metrics_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    assert json.loads(line).get("event") != "requires_waived"

    def test_gate_fix_raising_keeps_violation_and_does_not_recurse(self):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("base_freshness",))
        gate = MagicMock()
        gate.check.side_effect = lambda body, labels: [_v(rule_id="base_freshness.behind_base", auto_fixable=True)]
        gate.fix.side_effect = RuntimeError("rebase conflict")

        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"base_freshness": gate}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                with stand_in_repair_step(andon=Andon(kind="blocked")):
                    rc = map_step_result(
                        StepResult(status="done", markers=["IMPL_DONE"]),
                        step_id="p1",
                        context=_make_ctx(),
                        step_cfg=cfg,
                    )
        assert rc != 0
        assert gate.fix.call_count == 1


class TestEnvironmentViolationBlocked:
    """Ref: sumipan/nexus#8074 AC5–AC6 — environment failures block without repair."""

    def test_environment_violation_raises_blocked_andon_without_repair(self):
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        cfg = StepConfig(module="issuesmith.steps.test", requires=("tests",))
        gate = _fail_gate(rule_id="tests.environment", auto_fixable=False)
        repair = RepairStepBoundary()
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"tests": gate},
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(repair),
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "p1", _make_ctx(), repair_count=0)
        assert rc == 1
        assert repair.launches == []
        raised = _raised_andons(forge)[0]
        assert raised.kind == "blocked"
        assert raised.rule_id == "tests.environment"
        assert raised.options == ["resume_from_p1"]
        assert "tests.environment" in raised.summary

    def test_environment_violation_preferred_over_repairable_lint(self):
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        cfg = StepConfig(module="issuesmith.steps.test", requires=("tests", "lint"))
        tests_gate = _fail_gate(rule_id="tests.interrupted", auto_fixable=False)
        lint_gate = _fail_gate(rule_id="lint.E501", auto_fixable=True)
        repair = RepairStepBoundary()
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"tests": tests_gate, "lint": lint_gate},
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(repair),
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "p1", _make_ctx(), repair_count=0)
        assert rc == 1
        assert repair.launches == []
        raised = _raised_andons(forge)[0]
        assert raised.kind == "blocked"
        assert raised.rule_id == "tests.interrupted"


class TestEnvironmentRuleNonRepairable:
    """Ref: sumipan/nexus#8074 AC8 — environment rule_ids are non-repairable."""

    def test_environment_rules_non_repairable_collection_stays_repairable(self):
        from issuesmith.gates import ENVIRONMENT_RULE_IDS, is_non_repairable_rule_id

        for rule_id in ENVIRONMENT_RULE_IDS:
            assert is_non_repairable_rule_id(rule_id) is True
        assert is_non_repairable_rule_id("tests.collection_error") is False


class TestIssueInputViolationAndon:
    """Issue-body gates skip worktree repair and raise decision andon instead (nexus #6523)."""


    def test_decision_andon_options_start_with_design_step_resume(self):
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        cfg = StepConfig(module="", requires=("deps",))
        gate = _fail_gate(
            "deps.unparsed_dependency_section",
            auto_fixable=False,
        )
        repair = RepairStepBoundary()
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"deps": gate},
            ),
            patch("issuesmith.ops.dispatch._design_step_id", return_value="b1"),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(repair),
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            run_requires_loop(cfg, "p0", _make_ctx())
        raised = _raised_andons(forge)[0]
        assert raised.options == ["resume_from_b1", "split", "reject"]

    def test_decision_andon_facts_list_issue_gate_rule_ids(self):
        """Refs #9452 AC-6."""
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        cfg = StepConfig(module="", requires=("deps",))
        gate = _fail_gate(
            "deps.unparsed_dependency_section",
            auto_fixable=False,
        )
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"deps": gate},
            ),
            patch("issuesmith.ops.dispatch._design_step_id", return_value="b1"),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(RepairStepBoundary()),
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            run_requires_loop(cfg, "p0", _make_ctx())
        facts = _raised_andons(forge)[0].facts
        assert facts["trigger"] == "non_repairable"
        assert facts["issue_gate_rule_ids"] == ["deps.unparsed_dependency_section"]


class TestRequiresLoopAndonFacts:
    """Refs #8075 AC-9 — requires-loop andon facts by stop trigger."""

    @pytest.mark.parametrize(
        ("case", "expected_trigger", "expected_rule_ids"),
        [
            ("gate_build", "gate_error", []),
            ("gate_exception", "gate_error", []),
            ("environment", "non_repairable", ["tests.environment"]),
            ("non_repairable", "non_repairable", ["deps.unparsed_dependency_section"]),
            ("oscillation", "repair_oscillation", ["tests.pytest_failure"]),
            ("no_progress_limit", "repair_limit", ["tests.pytest_failure"]),
            ("safety_limit", "repair_limit", ["tests.pytest_failure"]),
        ],
    )
    def test_stop_path_facts(self, case, expected_trigger, expected_rule_ids):
        from issuesmith.config import RepairConfig, StepConfig
        from issuesmith.gates import GateBuildError
        from issuesmith.ops.dispatch import run_requires_loop

        gate_id = "deps" if case == "non_repairable" else "tests"
        rule_id = (
            "deps.unparsed_dependency_section"
            if case == "non_repairable"
            else "tests.environment"
            if case == "environment"
            else "tests.pytest_failure"
        )
        gate = _fail_gate(rule_id, auto_fixable=False)
        if case == "gate_exception":
            gate.check.side_effect = RuntimeError("gate exploded")
        cfg = StepConfig(
            module="issuesmith.steps.test",
            requires=(gate_id,),
            repair=RepairConfig(max=3),
        )
        kwargs = {}
        if case == "oscillation":
            kwargs.update(
                _prev_blocking_fingerprints=frozenset(
                    {("tests.pytest_failure", "", "test violation")}
                ),
                _total_repair_count=1,
            )
        elif case == "no_progress_limit":
            kwargs["repair_count"] = 3
        elif case == "safety_limit":
            kwargs.update(_total_repair_count=4, _initial_blocking_count=1)

        build = (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                side_effect=GateBuildError("missing"),
            )
            if case == "gate_build"
            else patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={gate_id: gate},
            )
        )
        with (
            build,
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(RepairStepBoundary()),
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "p1", _make_ctx(), **kwargs)
        assert rc == 1
        facts = _raised_andons(forge)[0].facts
        assert facts["failed_step"] == "p1"
        assert facts["trigger"] == expected_trigger
        assert facts["rule_ids"] == expected_rule_ids
        if case in {"oscillation", "no_progress_limit", "safety_limit"}:
            assert isinstance(facts["repairs"], int)
            assert isinstance(facts["no_progress"], int)


class TestReviewRereviewContext:
    """Refs #9041 — pass prior review findings and repair diff after repair."""

    def test_requires_loop_passes_review_findings_after_repair(self):
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop
        from issuesmith.repair import RequiresResult

        finding_a = Violation(
            rule_id="review.review",
            severity="fail",
            message="finding one",
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )
        finding_b = Violation(
            rule_id="review.review",
            severity="fail",
            message="finding two",
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )
        evaluations: list[dict[str, str]] = []

        def _capture_build(_gate_ids, eval_context, _step_id=""):
            evaluations.append(dict(eval_context))
            return {"review": MagicMock()}

        cfg = StepConfig(module="issuesmith.steps.test", requires=("review",))
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                side_effect=_capture_build,
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch(
                "issuesmith.repair.evaluate_requires",
                side_effect=[
                    RequiresResult(blocking=[finding_a, finding_b]),
                    RequiresResult(blocking=[]),
                ],
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(),
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "review", _make_ctx())
        assert rc is None
        assert len(evaluations) == 2
        assert evaluations[1]["previous_findings"] == "- finding one\n- finding two"

    def test_requires_loop_previous_findings_excludes_other_gates(self):
        from issuesmith.config import StepConfig
        from issuesmith.gates.review import previous_findings
        from issuesmith.ops.dispatch import run_requires_loop
        from issuesmith.repair import RequiresResult

        review_finding = Violation(
            rule_id="review.review",
            severity="fail",
            message="scope gap",
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )
        mixed = [
            _v(rule_id="lint.E501", auto_fixable=False),
            review_finding,
            _v(rule_id="review.review.engine_error", auto_fixable=False),
        ]
        assert previous_findings(mixed, "review") == "- scope gap"

        evaluations: list[dict[str, str]] = []

        def _capture_build(_gate_ids, eval_context, _step_id=""):
            evaluations.append(dict(eval_context))
            return {"review": MagicMock(), "lint": MagicMock()}

        blocking = [
            _v(rule_id="lint.E501", auto_fixable=False),
            review_finding,
        ]
        cfg = StepConfig(
            module="issuesmith.steps.test",
            requires=("lint", "review"),
        )
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                side_effect=_capture_build,
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch(
                "issuesmith.repair.evaluate_requires",
                side_effect=[
                    RequiresResult(blocking=blocking),
                    RequiresResult(blocking=[]),
                ],
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
            stand_in_repair_step(),
        ):
            mock_forge.return_value = _RecordingForge()
            run_requires_loop(cfg, "review", _make_ctx())
        assert evaluations[1]["previous_findings"] == "- scope gap"

    def test_requires_loop_passes_repair_diff_after_repair(self, tmp_path):
        import subprocess

        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        repo = tmp_path / "wt"
        repo.mkdir()
        subprocess.run(
            ["git", "init", "-b", "main"], cwd=repo, capture_output=True, check=True
        )
        subprocess.run(
            ["git", "config", "user.email", "t@example.com"],
            cwd=repo,
            capture_output=True,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "T"],
            cwd=repo,
            capture_output=True,
            check=True,
        )
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, capture_output=True, check=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            capture_output=True,
            check=True,
        )
        (repo / "legacy.txt").write_text("old\n", encoding="utf-8")
        subprocess.run(["git", "add", "legacy.txt"], cwd=repo, capture_output=True, check=True)
        subprocess.run(
            ["git", "commit", "-m", "legacy"],
            cwd=repo,
            capture_output=True,
            check=True,
        )

        evaluations: list[dict[str, str]] = []

        def _capture_build(_gate_ids, eval_context, _step_id=""):
            evaluations.append(dict(eval_context))
            return {"review": MagicMock()}

        def _repair_with_commit(_violations, _step_id, _context):
            (repo / "repair.txt").write_text("fixed\n", encoding="utf-8")
            subprocess.run(["git", "add", "repair.txt"], cwd=repo, capture_output=True, check=True)
            subprocess.run(
                ["git", "commit", "-m", "repair"],
                cwd=repo,
                capture_output=True,
                check=True,
            )
            return None

        from issuesmith.repair import RequiresResult

        cfg = StepConfig(module="issuesmith.steps.test", requires=("review",))
        ctx = {**_make_ctx(), "worktree_path": str(repo)}
        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                side_effect=_capture_build,
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch(
                "issuesmith.repair.evaluate_requires",
                side_effect=[
                    RequiresResult(
                        blocking=[_v(rule_id="review.review", auto_fixable=False)]
                    ),
                    RequiresResult(blocking=[]),
                ],
            ),
            patch(
                "issuesmith.ops.dispatch._run_repair_step",
                side_effect=_repair_with_commit,
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "review", ctx)
        assert rc is None
        repair_diff = evaluations[1]["repair_diff"]
        assert "repair.txt" in repair_diff
        assert "legacy.txt" not in repair_diff
