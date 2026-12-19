"""Tests for dispatch map_step_result and allow_paths (#3626).

Covers: gate-exception→broken / preexisting-non-blocking / derived allow_paths.
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from unittest.mock import MagicMock, patch

from issuesmith.config import StepConfig
from issuesmith.gate_registry import Violation
from issuesmith.repair import RequiresResult
from tests._requires_helpers import (
    RepairStepBoundary,
    _error_gate,
    _fail_gate,
    _make_ctx,
    _raised_andons,
    _RecordingForge,
    _v,
    stand_in_repair_step,
)


class TestDispatchGateException:
    """AC-5: gate exception → andon(broken), no repair attempted."""

    @staticmethod
    def _unicode_decode_gate():
        class _Gate:
            def check(self, body, labels):
                b"\x89".decode("utf-8")
                return []

        return _Gate()

    def test_gate_exception_summary_names_gate_and_type(self):
        """Refs #10479 AC2 — summary names gate id and exception type."""
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        gate = self._unicode_decode_gate()
        cfg = StepConfig(
            module="issuesmith.steps.test",
            requires=("host.mod:GATE",),
        )
        with patch(
            "issuesmith.ops.dispatch._build_requires_gates",
            return_value={"host.mod:GATE": gate},
        ):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                rc = map_step_result(
                    StepResult(status="done", markers=["IMPL_DONE"]),
                    step_id="p1",
                    context=_make_ctx(),
                    step_cfg=cfg,
                )
        assert rc == 1
        andon = _raised_andons(forge)[0]
        assert "host.mod:GATE" in andon.summary
        assert "UnicodeDecodeError" in andon.summary

    def test_gate_exception_evidence_has_file_and_line(self):
        """Refs #10479 AC3 — evidence includes test file and raise line."""
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        gate = self._unicode_decode_gate()
        lines, start = inspect.getsourcelines(gate.check)
        decode_line = next(
            start + offset
            for offset, line in enumerate(lines)
            if 'decode("utf-8")' in line
        )
        cfg = StepConfig(
            module="issuesmith.steps.test",
            requires=("host.mod:GATE",),
        )
        with patch(
            "issuesmith.ops.dispatch._build_requires_gates",
            return_value={"host.mod:GATE": gate},
        ):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                map_step_result(
                    StepResult(status="done", markers=["IMPL_DONE"]),
                    step_id="p1",
                    context=_make_ctx(),
                    step_cfg=cfg,
                )
        andon = _raised_andons(forge)[0]
        assert "test_dispatch_requires.py" in andon.evidence
        assert f"line {decode_line}" in andon.evidence

    def test_gate_exception_does_not_emit_markers(self, capsys):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("scope",))

        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"scope": _error_gate()}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                map_step_result(
                    StepResult(status="done", markers=["IMPL_DONE"]),
                    step_id="p2",
                    context=_make_ctx(),
                    step_cfg=cfg,
                )
        assert "PIPELINE_STATUS" not in capsys.readouterr().out


class TestDispatchPreexisting:
    """AC-6: preexisting violations do not block; they are visualized only."""

    def test_preexisting_violation_does_not_block(self, capsys):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(module="issuesmith.steps.test", requires=("scope",))
        gate = _fail_gate(rule_id="scope.old_issue")

        with patch("issuesmith.ops.dispatch._build_requires_gates", return_value={"scope": gate}):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                with patch(
                    "issuesmith.ops.dispatch._get_preexisting_rule_ids",
                    return_value=frozenset({"scope.old_issue"}),
                ):
                    rc = map_step_result(
                        StepResult(status="done", markers=["IMPL_DONE"]),
                        step_id="p2",
                        context=_make_ctx(),
                        step_cfg=cfg,
                    )
        assert rc == 0
        from ghdag.dag import parse_reply_block

        out = capsys.readouterr().out
        block = parse_reply_block(out)
        assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"

        # No andon raised — the RetrySignal propagated up


# ---------------------------------------------------------------------------
# AC-2c: worktree gate with None worktree_path → GateBuildError → andon(broken)
# ---------------------------------------------------------------------------


class TestDispatchGateBuildError:
    """AC-2c: gate build failure → andon(broken) with 'could not be built' summary."""

    def test_gate_build_error_produces_andon_broken(self, capsys):
        from issuesmith.config import StepConfig
        from issuesmith.contract import StepResult
        from issuesmith.gates import GateBuildError
        from issuesmith.ops.dispatch import map_step_result

        cfg = StepConfig(
            module="issuesmith.steps.test",
            requires=("lint",),
            input_kind="worktree",
        )

        with patch(
            "issuesmith.ops.dispatch._build_requires_gates",
            side_effect=GateBuildError("gate 'lint' requires worktree_path but context has none"),
        ):
            with patch("issuesmith.ops.dispatch.get_forge") as mock_forge:
                forge = _RecordingForge()
                mock_forge.return_value = forge
                rc = map_step_result(
                    StepResult(status="done", markers=["IMPL_DONE"]),
                    step_id="p2",
                    context=_make_ctx(),
                    step_cfg=cfg,
                )
        assert rc == 1
        andon_arg = _raised_andons(forge)[0]
        assert andon_arg is not None
        assert andon_arg.kind == "broken"
        assert "could not be built" in andon_arg.summary


# ---------------------------------------------------------------------------
# AC-3c: _context_to_step passes repair fields
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# #3756 AC-3b: derived_allow_paths kept across repairs; repair instruction text
# ---------------------------------------------------------------------------


class TestDerivedAllowPaths:
    def test_command_tests_gate_derived_reaches_context_and_repair(self, tmp_path):
        from dataclasses import asdict

        from issuesmith.config import StepConfig
        from issuesmith.gates import GATE_REGISTRY, GateBuildContext
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import run_requires_loop

        state = {"repaired": False, "calls": 0}

        def fake_tests_check(self, body, labels):
            state["calls"] += 1
            if state["repaired"]:
                self.derived_allow_paths = []
                return []
            self.derived_allow_paths = ["tests/test_uses_mod.py"]
            return [_v(rule_id="tests.junit_failure")]

        def fake_changed(root, base):
            if state["repaired"]:
                return ["src/pkg/mod.py", "tests/test_uses_mod.py"]
            return ["src/pkg/mod.py"]

        repair_contexts: list[dict] = []
        repair = RepairStepBoundary()

        def _on_repair_run(ctx):
            repair_contexts.append(asdict(ctx))
            state["repaired"] = True

        repair.on_run = _on_repair_run

        cfg = StepConfig(
            module="", requires=("tests", "pr_scope"), input_kind="worktree",
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(tmp_path),
            "allow_paths": "- src/pkg/mod.py",
        }

        def _tests_registry_build(ctx: GateBuildContext) -> CommandTestsGate:
            assert ctx.worktree_path is not None
            return CommandTestsGate(
                ctx.worktree_path,
                ctx.base_branch,
                ["true"],
                allow_paths=list(ctx.allow_paths),
            )

        tests_entry = replace(GATE_REGISTRY["tests"], build=_tests_registry_build)

        with (
            patch.dict(GATE_REGISTRY, {"tests": tests_entry}),
            patch.object(CommandTestsGate, "check", fake_tests_check),
            patch("issuesmith.gates.worktree.changed_files", side_effect=fake_changed),
            patch("issuesmith.gates.worktree.check_derived_test_guard", return_value=[]),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            stand_in_repair_step(repair),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "p1", context)

        assert rc is None
        assert _raised_andons(forge) == []
        assert state["calls"] == 2
        assert context["derived_allow_paths"] == "tests/test_uses_mod.py"
        assert repair_contexts[0]["derived_allow_paths"] == "tests/test_uses_mod.py"
        assert context["allow_paths"] == "- src/pkg/mod.py"

    def _repair_text(self, context: dict) -> str:
        from issuesmith.ops.dispatch import _run_repair_step

        captured: dict = {}

        def fake_step(step_id, ctx):
            captured.update(ctx)
            return 0

        with patch("issuesmith.ops.dispatch._try_python_step", side_effect=fake_step):
            assert _run_repair_step([_v("tests.pytest_failure")], "p1", context) is None
        return captured["repair_violations"]


    def test_repair_instruction_unchanged_without_derived(self):
        text = self._repair_text({"issue_number": "42"})
        assert text == (
            "Fix only the violations below with the smallest possible diff. "
            "Do not touch files outside allow_paths.\n"
            "- tests.pytest_failure: test violation"
        )

    def test_repair_lists_allow_paths_before_violations(self):
        """Refs #9741 AC1 — allow_paths block in repair_violations."""
        text = self._repair_text(
            {"issue_number": "42", "allow_paths": "- src/pkg/**\n- tests/test_x.py"},
        )
        assert text == (
            "Fix only the violations below with the smallest possible diff. "
            "Do not touch files outside allow_paths.\n"
            "allow_paths:\n"
            "- src/pkg/**\n"
            "- tests/test_x.py\n"
            "- tests.pytest_failure: test violation"
        )

    def test_repair_lists_allow_paths_and_derived_allow_paths(self):
        """Refs #9741 AC2 — both path blocks precede violations."""
        text = self._repair_text(
            {
                "issue_number": "42",
                "allow_paths": "- src/pkg/**",
                "derived_allow_paths": "tests/test_y.py",
            },
        )
        assert text == (
            "Fix only the violations below with the smallest possible diff. "
            "Do not touch files outside allow_paths and derived_allow_paths.\n"
            "allow_paths:\n"
            "- src/pkg/**\n"
            "derived_allow_paths:\n"
            "- tests/test_y.py\n"
            "- tests.pytest_failure: test violation"
        )

    def test_repair_omits_allow_paths_for_unrestricted_marker(self):
        """Refs #9741 AC3 — unrestricted placeholder yields no allow_paths block."""
        from issuesmith.ops.publish import _UNRESTRICTED_ALLOW_PATHS

        text = self._repair_text(
            {"issue_number": "42", "allow_paths": _UNRESTRICTED_ALLOW_PATHS},
        )
        assert text == (
            "Fix only the violations below with the smallest possible diff. "
            "Do not touch files outside allow_paths.\n"
            "- tests.pytest_failure: test violation"
        )

    def test_repair_uses_fresh_allow_paths_from_issue_body(self):
        """Refs #9741 AC4 — repair sees widened allow_paths; caller context unchanged."""
        from issuesmith.config import StepConfig
        from issuesmith.ops.dispatch import run_requires_loop

        issue_body = """```yaml
allow_paths:
  - src/old.py
  - src/new.py
```
"""
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "allow_paths": "- src/old.py",
        }
        cfg = StepConfig(module="issuesmith.steps.test", requires=("scope",))
        result = RequiresResult(blocking=[_v(rule_id="lint.E501")])
        repair_texts: list[str] = []

        def _capture_repair(ctx):
            repair_texts.append(ctx.repair_violations)

        repair = RepairStepBoundary()

        def _on_repair(ctx):
            _capture_repair(ctx)

        repair.on_run = _on_repair

        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"scope": _fail_gate(rule_id="lint.E501")},
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=issue_body),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            stand_in_repair_step(repair),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            mock_forge.return_value = _RecordingForge()
            state = {"repaired": False}

            def _second_pass(*_args, **_kwargs):
                if not state["repaired"]:
                    state["repaired"] = True
                    return result
                return RequiresResult(blocking=[])

            with patch("issuesmith.repair.evaluate_requires", side_effect=_second_pass):
                rc = run_requires_loop(cfg, "p1", context)

        assert rc is None
        assert context["allow_paths"] == "- src/old.py"
        assert len(repair_texts) == 1
        assert "- src/new.py\n" in repair_texts[0]


def test_map_step_result_prints_derived_allow_paths_block(capsys) -> None:
    """Refs sumipan/issuesmith#7401 AC4 — derived block precedes done marker."""
    from issuesmith.contract import StepResult
    from issuesmith.ops.dispatch import map_step_result

    context = {
        "issue_number": "42",
        "workflow_name": "develop",
        "derived_allow_paths": "tests/a.py\ntests/b.py",
    }
    rc = map_step_result(
        StepResult(status="done", markers=["IMPL_DONE"]),
        step_id="implement",
        context=context,
        step_cfg=StepConfig(),
    )
    out = capsys.readouterr().out
    assert rc == 0
    marker_pos = out.index("```ghdag")
    # write_reply_block prepends one newline before the fence (#7728).
    block = "derived_allow_paths:\n  - tests/a.py\n  - tests/b.py\n\n"
    assert out[:marker_pos] == block
class TestReviewEngineErrorAndon:
    """Refs sumipan/nexus#6604 — review engine_error offers resume_from_<step>."""

    def test_cp2_engine_error_andon_includes_resume(self):
        from issuesmith.ops.dispatch import run_requires_loop

        engine_v = Violation(
            rule_id="review.cp2.engine_error",
            severity="fail",
            message="review failed without output",
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )
        result = RequiresResult(blocking=[engine_v])
        step_cfg = StepConfig(module="issuesmith.steps.test", requires=("review",))

        with (
            patch(
                "issuesmith.ops.dispatch._build_requires_gates",
                return_value={"review": MagicMock()},
            ),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch("issuesmith.repair.evaluate_requires", return_value=result),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(step_cfg, "cp2", _make_ctx())

        assert rc == 1
        andon = _raised_andons(forge)[0]
        assert andon.kind == "decision"
        assert andon.options == ["resume_from_cp2", "split", "reject"]
