"""dispatch requires: gate build, recheck, and flaky recording."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from issuesmith.config import RepairConfig, ReviewConfig, StepConfig
from tests import _requires_helpers as _helpers
from tests._requires_helpers import (
    RepairStepBoundary,
    _fail_gate,
    _pass_gate,
    _raised_andons,
    _RecordingForge,
    _v,
    stand_in_repair_step,
)

nexus_config = _helpers.nexus_config

pytestmark = pytest.mark.usefixtures("nexus_config")


class TestWorktreePathResolution:
    """Refs sumipan/issuesmith#7640 — GateBuildContext worktree_path is absolute under config root."""

    def test_relative_worktree_path_resolved_against_config_root(
        self, tmp_path, monkeypatch,
    ):
        import yaml

        from issuesmith.config import get_config
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import _build_requires_gates

        config_root = get_config().root
        rel = Path(f".pytest-dispatch-wt-{uuid.uuid4().hex[:8]}")
        wt_abs = (config_root / rel).resolve()
        wt_abs.mkdir(parents=True)
        checks_dir = wt_abs / ".issuesmith"
        checks_dir.mkdir()
        (checks_dir / "checks.yaml").write_text(
            yaml.safe_dump({"test": {"command": ["true"]}}),
            encoding="utf-8",
        )
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        assert elsewhere.resolve() != config_root.resolve()
        monkeypatch.chdir(elsewhere)
        from issuesmith.target_checks import load_target_checks

        monkeypatch.setattr(
            "issuesmith.gates.worktree._load_declared_checks",
            lambda worktree_path, _base_branch: load_target_checks(worktree_path),
        )
        try:
            gates = _build_requires_gates(
                ("tests",),
                {
                    "worktree_path": rel.as_posix(),
                    "base_branch": "main",
                    "allow_paths": "",
                },
            )
            gate = gates["tests"]
            assert isinstance(gate, CommandTestsGate)
            assert gate._root == wt_abs
        finally:
            shutil.rmtree(wt_abs)

    def test_absolute_worktree_path_passed_through_to_pytest(self, tmp_path, monkeypatch):
        import yaml

        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import _build_requires_gates

        wt_abs = tmp_path.resolve()
        checks_dir = wt_abs / ".issuesmith"
        checks_dir.mkdir()
        (checks_dir / "checks.yaml").write_text(
            yaml.safe_dump({"test": {"command": ["true"]}}),
            encoding="utf-8",
        )
        from issuesmith.target_checks import load_target_checks

        monkeypatch.setattr(
            "issuesmith.gates.worktree._load_declared_checks",
            lambda worktree_path, _base_branch: load_target_checks(worktree_path),
        )
        gates = _build_requires_gates(
            ("tests",),
            {
                "worktree_path": str(wt_abs),
                "base_branch": "main",
                "allow_paths": "",
            },
        )
        gate = gates["tests"]
        assert isinstance(gate, CommandTestsGate)
        assert gate._root == wt_abs

# ---------------------------------------------------------------------------
# recheck gates — HEAD-aware requires extension (sumipan/issuesmith#7676)
# ---------------------------------------------------------------------------

def _init_git_worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"],
        cwd=repo, capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"],
        cwd=repo, capture_output=True, check=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo, capture_output=True, check=True,
    )
    return repo


class TestRecheckGates:
    def test_recheck_gates_skipped_when_head_unchanged(self, tmp_path: Path) -> None:
        """Refs sumipan/issuesmith#7676 AC3 — stable HEAD never evaluates recheck."""
        from issuesmith.ops.dispatch import run_requires_loop

        wt = _init_git_worktree(tmp_path)
        built: list[tuple[str, ...]] = []

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            return {g: _pass_gate() for g in gate_ids}

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(wt),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        ):
            rc = run_requires_loop(cfg, "review", context)
        assert rc is None
        assert built == [("scope",)]

    def test_recheck_gates_run_after_repair_commit(self, tmp_path: Path) -> None:
        """Refs sumipan/issuesmith#7676 AC4 — post-repair evaluation includes recheck."""
        from issuesmith.ops.dispatch import run_requires_loop

        wt = _init_git_worktree(tmp_path)
        built: list[tuple[str, ...]] = []
        scope_calls = {"n": 0}

        def _scope_check():
            scope_calls["n"] += 1
            if scope_calls["n"] == 1:
                return _fail_gate()
            return _pass_gate()

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            out = {"scope": _scope_check()}
            if "recheck_stub" in gate_ids:
                out["recheck_stub"] = _fail_gate(rule_id="recheck_stub.fail")
            return out

        repair = RepairStepBoundary()

        def _commit_on_repair(ctx):
            (wt / "extra.txt").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "add", "extra.txt"], cwd=wt, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "repair commit"],
                cwd=wt, check=True, capture_output=True,
            )

        repair.on_run = _commit_on_repair

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
            repair=RepairConfig(max=1),
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(wt),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            stand_in_repair_step(repair),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "review", context)
        assert rc == 1
        assert ("scope", "recheck_stub") in built
        assert _raised_andons(forge)

    def test_passed_requires_gate_not_rerun_after_head_move(self, tmp_path: Path) -> None:
        """Refs #10187 AC1 — passed requires gates are skipped after HEAD moves."""
        from issuesmith.ops.dispatch import run_requires_loop

        wt = _init_git_worktree(tmp_path)
        built: list[tuple[str, ...]] = []
        scope_calls = {"n": 0}

        class _CommittingGate:
            def check(self, body, labels):
                scope_calls["n"] += 1
                if scope_calls["n"] == 1:
                    (wt / "mid.txt").write_text("y\n", encoding="utf-8")
                    subprocess.run(["git", "add", "mid.txt"], cwd=wt, check=True, capture_output=True)
                    subprocess.run(
                        ["git", "commit", "-m", "mid-eval commit"],
                        cwd=wt, check=True, capture_output=True,
                    )
                return []

            def fix(self, inp):
                return inp

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            out: dict[str, object] = {}
            if "scope" in gate_ids:
                out["scope"] = _CommittingGate()
            if "recheck_stub" in gate_ids:
                out["recheck_stub"] = _pass_gate()
            return out

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(wt),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        ):
            rc = run_requires_loop(cfg, "review", context)
        assert rc is None
        assert built == [("scope",), ("recheck_stub",)]
        assert scope_calls["n"] == 1

    def test_recheck_failure_after_head_move_fails_step(self, tmp_path: Path) -> None:
        """Refs #10187 AC2 — recheck failure after HEAD move raises andon."""
        from issuesmith.ops.dispatch import run_requires_loop

        wt = _init_git_worktree(tmp_path)
        built: list[tuple[str, ...]] = []
        scope_calls = {"n": 0}
        recheck_calls = {"n": 0}

        class _CommittingGate:
            def check(self, body, labels):
                scope_calls["n"] += 1
                if scope_calls["n"] == 1:
                    (wt / "mid.txt").write_text("y\n", encoding="utf-8")
                    subprocess.run(["git", "add", "mid.txt"], cwd=wt, check=True, capture_output=True)
                    subprocess.run(
                        ["git", "commit", "-m", "mid-eval commit"],
                        cwd=wt, check=True, capture_output=True,
                    )
                return []

            def fix(self, inp):
                return inp

        class _FailingRecheck:
            def check(self, body, labels):
                recheck_calls["n"] += 1
                return [_v(rule_id="recheck_stub.fail")]

            def fix(self, inp):
                return inp

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            out: dict[str, object] = {}
            if "scope" in gate_ids:
                out["scope"] = _CommittingGate()
            if "recheck_stub" in gate_ids:
                out["recheck_stub"] = _FailingRecheck()
            return out

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
            repair=RepairConfig(max=0),
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(wt),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            forge = _RecordingForge()
            mock_forge.return_value = forge
            rc = run_requires_loop(cfg, "review", context)
        assert rc == 1
        assert scope_calls["n"] == 1
        assert recheck_calls["n"] == 1
        assert _raised_andons(forge)

    def test_passed_requires_gate_not_rerun_after_recheck_repair(self, tmp_path: Path) -> None:
        """Refs #10187 AC3 — scope not re-run when recheck is repaired after HEAD move."""
        from issuesmith.ops.dispatch import run_requires_loop

        wt = _init_git_worktree(tmp_path)
        built: list[tuple[str, ...]] = []
        scope_calls = {"n": 0}
        recheck_calls = {"n": 0}

        class _CommittingGate:
            def check(self, body, labels):
                scope_calls["n"] += 1
                if scope_calls["n"] == 1:
                    (wt / "mid.txt").write_text("y\n", encoding="utf-8")
                    subprocess.run(["git", "add", "mid.txt"], cwd=wt, check=True, capture_output=True)
                    subprocess.run(
                        ["git", "commit", "-m", "mid-eval commit"],
                        cwd=wt, check=True, capture_output=True,
                    )
                return []

            def fix(self, inp):
                return inp

        def _recheck_gate():
            recheck_calls["n"] += 1
            if recheck_calls["n"] == 1:
                return _fail_gate(rule_id="recheck_stub.fail")
            return _pass_gate()

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            out: dict[str, object] = {}
            if "scope" in gate_ids:
                out["scope"] = _CommittingGate()
            if "recheck_stub" in gate_ids:
                out["recheck_stub"] = _recheck_gate()
            return out

        repair = RepairStepBoundary()

        def _commit_on_repair(ctx):
            (wt / "repair.txt").write_text("z\n", encoding="utf-8")
            subprocess.run(["git", "add", "repair.txt"], cwd=wt, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "recheck repair"],
                cwd=wt, check=True, capture_output=True,
            )

        repair.on_run = _commit_on_repair

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
            repair=RepairConfig(max=1),
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(wt),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            stand_in_repair_step(repair),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "review", context)
        assert rc is None
        assert built == [("scope",), ("recheck_stub",), ("recheck_stub",)]
        assert scope_calls["n"] == 1

    def test_recheck_from_first_eval_when_head_unreadable(self, tmp_path: Path) -> None:
        """Refs sumipan/issuesmith#7676 AC6 — non-repo worktree_path always includes recheck."""
        from issuesmith.ops.dispatch import run_requires_loop

        not_git = tmp_path / "not-a-repo"
        not_git.mkdir()
        built: list[tuple[str, ...]] = []

        def _capture_build(gate_ids, *_args, **_kwargs):
            built.append(tuple(gate_ids))
            return {g: _pass_gate() for g in gate_ids}

        cfg = StepConfig(
            module="",
            requires=("scope",),
            recheck=("recheck_stub",),
            input_kind="worktree",
        )
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(not_git),
        }
        with (
            patch("issuesmith.ops.dispatch._build_requires_gates", side_effect=_capture_build),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        ):
            rc = run_requires_loop(cfg, "review", context)
        assert rc is None
        assert built == [("scope", "recheck_stub")]


class TestFlakyRecording:
    def test_record_called_once_when_flaky_present(self, tmp_path):
        """AC-13 — dispatch records flaky_tests once per requires evaluation."""
        from dataclasses import replace

        from issuesmith.config import StepConfig
        from issuesmith.flaky_tests import FlakyTestCase
        from issuesmith.gates import GATE_REGISTRY, GateBuildContext
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import run_requires_loop

        recorded: list[int] = []

        def fake_record(cases, context, step_id):
            recorded.append(len(cases))

        def fake_tests_check(self, body, labels):
            self.flaky_tests = [
                FlakyTestCase(test_id="t::x", file="tests/x.py"),
            ]
            return []

        cfg = StepConfig(module="", requires=("tests",), input_kind="worktree")
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(tmp_path),
            "target_repo": "example/repo",
        }

        def _tests_registry_build(ctx: GateBuildContext) -> CommandTestsGate:
            assert ctx.worktree_path is not None
            return CommandTestsGate(
                ctx.worktree_path,
                ctx.base_branch,
                ["true"],
            )

        tests_entry = replace(GATE_REGISTRY["tests"], build=_tests_registry_build)

        with (
            patch.dict(GATE_REGISTRY, {"tests": tests_entry}),
            patch.object(CommandTestsGate, "check", fake_tests_check),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch(
                "issuesmith.ops.dispatch._record_flaky_from_gates",
                side_effect=fake_record,
            ),
        ):
            rc = run_requires_loop(cfg, "p1", context)

        assert rc is None
        assert recorded == [1]

    def test_record_called_when_blocking_and_flaky(self, tmp_path):
        """AC-13 — blocking requires still records flaky_tests once."""
        from dataclasses import replace

        from issuesmith.config import StepConfig
        from issuesmith.flaky_tests import FlakyTestCase
        from issuesmith.gates import GATE_REGISTRY, GateBuildContext
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import run_requires_loop

        recorded: list[int] = []

        def fake_record(cases, context, step_id):
            recorded.append(len(cases))

        def fake_tests_check(self, body, labels):
            self.flaky_tests = [FlakyTestCase(test_id="t::x", file="tests/x.py")]
            return [_v(rule_id="tests.junit_failure")]

        cfg = StepConfig(module="", requires=("tests",), input_kind="worktree")
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(tmp_path),
            "target_repo": "example/repo",
        }

        def _tests_registry_build(ctx: GateBuildContext) -> CommandTestsGate:
            return CommandTestsGate(ctx.worktree_path, ctx.base_branch, ["true"])

        tests_entry = replace(GATE_REGISTRY["tests"], build=_tests_registry_build)

        with (
            patch.dict(GATE_REGISTRY, {"tests": tests_entry}),
            patch.object(CommandTestsGate, "check", fake_tests_check),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch(
                "issuesmith.ops.dispatch._record_flaky_from_gates",
                side_effect=fake_record,
            ),
            patch("issuesmith.ops.dispatch.get_forge") as mock_forge,
        ):
            mock_forge.return_value = _RecordingForge()
            rc = run_requires_loop(cfg, "p1", context)

        assert rc == 1
        assert recorded and all(n == 1 for n in recorded)

    def test_record_not_called_without_flaky(self, tmp_path):
        """AC-13 — no flaky_tests means record hook is not invoked."""
        from dataclasses import replace

        from issuesmith.config import StepConfig
        from issuesmith.gates import GATE_REGISTRY, GateBuildContext
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import run_requires_loop

        def fake_tests_check(self, body, labels):
            self.flaky_tests = []
            return []

        cfg = StepConfig(module="", requires=("tests",), input_kind="worktree")
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(tmp_path),
        }

        def _tests_registry_build(ctx: GateBuildContext) -> CommandTestsGate:
            return CommandTestsGate(ctx.worktree_path, ctx.base_branch, ["true"])

        tests_entry = replace(GATE_REGISTRY["tests"], build=_tests_registry_build)

        with (
            patch.dict(GATE_REGISTRY, {"tests": tests_entry}),
            patch.object(CommandTestsGate, "check", fake_tests_check),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
            patch("issuesmith.ops.dispatch._record_flaky_from_gates") as record_mock,
        ):
            run_requires_loop(cfg, "p1", context)

        record_mock.assert_not_called()


class TestPreexistingStdout:
    def test_emits_parseable_block_when_only_preexisting_failures(self, tmp_path, capsys):
        """Refs #9981 AC-2 — zero blocking violations still print preexisting block."""
        from dataclasses import replace

        from issuesmith.config import StepConfig
        from issuesmith.gates import GATE_REGISTRY, GateBuildContext
        from issuesmith.gates.command import CommandTestsGate
        from issuesmith.ops.dispatch import run_requires_loop
        from issuesmith.preexisting_failures import PreexistingFailure, parse_blocks

        failure = PreexistingFailure(
            test_id="S::T1",
            file="tests/a.py",
            base_commit="a" * 40,
            command=("pytest",),
        )

        def fake_tests_check(self, body, labels):
            self.preexisting_failures = [failure]
            return []

        cfg = StepConfig(module="", requires=("tests",), input_kind="worktree")
        context = {
            "issue_number": "42",
            "workflow_name": "issuesmith",
            "base_branch": "main",
            "worktree_path": str(tmp_path),
            "target_repo": "example/repo",
        }

        def _tests_registry_build(ctx: GateBuildContext) -> CommandTestsGate:
            return CommandTestsGate(ctx.worktree_path, ctx.base_branch, ["true"])

        tests_entry = replace(GATE_REGISTRY["tests"], build=_tests_registry_build)

        with (
            patch.dict(GATE_REGISTRY, {"tests": tests_entry}),
            patch.object(CommandTestsGate, "check", fake_tests_check),
            patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
            patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        ):
            rc = run_requires_loop(cfg, "p1", context)

        assert rc is None
        reports = parse_blocks(capsys.readouterr().out)
        assert len(reports) == 1
        report = reports[0]
        assert report.target_repo == "example/repo"
        assert report.base_branch == "main"
        assert len(report.failures) == 1
        assert report.failures[0].test_id == failure.test_id
        assert report.failures[0].file == failure.file
        assert report.failures[0].base_commit == failure.base_commit
        assert report.failures[0].command == failure.command


def test_record_review_reverts_writes_one_line(tmp_path, monkeypatch):
    """Refs #10369 AC11 — review revert metrics line is written once per gate."""
    import json
    from unittest.mock import MagicMock

    from issuesmith.gates.review import ReviewGate, ReviewRevert
    from issuesmith.ops.dispatch import _record_review_reverts

    metrics = tmp_path / "metrics.jsonl"
    cfg = MagicMock()
    cfg.paths.metrics = metrics
    monkeypatch.setattr("issuesmith.ops.dispatch.get_config", lambda: cfg)

    review_cfg = ReviewConfig(
        role="review",
        template="t.md",
        success_status="CP2_PASS",
        failure_status="CP2_FAIL",
    )
    reverted_gate = ReviewGate(review_cfg, "cp2", tmp_path, {})
    reverted_gate.reverted = ReviewRevert(
        pre="a", post="b", verdict="pass", remote_reverted=True
    )
    plain_gate = ReviewGate(review_cfg, "cp2", tmp_path, {})

    _record_review_reverts(
        {"review": reverted_gate, "other": plain_gate}, "cp2", 7
    )

    lines = metrics.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["event"] == "review_change_reverted"
    assert row["step"] == "cp2"
    assert row["issue"] == 7
    assert row["pre"] == "a"
    assert row["post"] == "b"
    assert row["verdict"] == "pass"
    assert row["remote_reverted"] is True

    empty_metrics = tmp_path / "empty.jsonl"
    cfg.paths.metrics = empty_metrics
    _record_review_reverts({"review": plain_gate}, "cp2", 7)
    assert not empty_metrics.exists()

