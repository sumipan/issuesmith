"""AC-2 / AC-3 / AC-5 / AC-6 / AC-7: run_guarded --requires-step integration tests.

LLM execution (_execute) is mocked throughout.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from ghdag.dag import parse_reply_block

from issuesmith.config import StepConfig, reset_config_cache
from issuesmith.engine import extract_status_values


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), capture_output=True, check=True)


@pytest.fixture()
def fresh_repo(tmp_path: Path):
    """Minimal git repo with origin tracking for gate tests."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "test@test.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "README.md").write_text("hello\n", encoding="utf-8")
    _git(origin, "add", "README.md")
    _git(origin, "commit", "-m", "init")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(origin), str(clone)],
        capture_output=True, check=True,
    )
    _git(clone, "config", "user.email", "test@test.com")
    _git(clone, "config", "user.name", "Test")
    return clone


def _make_proc(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _make_step_cfg(requires: list[str] = None):
    from issuesmith.config import StepConfig
    return StepConfig(
        module="",
        requires=tuple(requires or []),
        input_kind="worktree",
        requires_declared=True,
    )


@pytest.fixture(autouse=True)
def declare_p1_in_steps(monkeypatch):
    """Refs #9807 — ``requires_step=p1`` must name a declared step after gate auto-resolution."""
    import issuesmith.config as config_mod

    original_get = config_mod.get_config

    def get_with_p1():
        cfg = original_get()
        existing = cfg.steps.get("p1")
        if existing is not None and existing.requires:
            return cfg
        steps = dict(cfg.steps)
        steps.setdefault(
            "p1",
            StepConfig(
                module="",
                requires=("lint",),
                input_kind="worktree",
                requires_declared=True,
            ),
        )
        return dataclasses.replace(cfg, steps=steps)

    monkeypatch.setattr(config_mod, "get_config", get_with_p1)


def _write_task_exec(
    tmp_path: Path,
    monkeypatch,
    *,
    step_name: str,
    task_uuid: str = "task-9807",
) -> Path:
    import issuesmith.config as config_mod

    exec_path = tmp_path / "exec.jsonl"
    exec_path.write_text(
        json.dumps(
            {
                "uuid": task_uuid,
                "annotations": {"step_name": step_name},
                "idempotency_key": "issuesmith:impl:42",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    original_get = config_mod.get_config

    def get_with_exec():
        cfg = original_get()
        return dataclasses.replace(
            cfg,
            paths=dataclasses.replace(cfg.paths, exec_jsonl=exec_path),
        )

    monkeypatch.setattr(config_mod, "get_config", get_with_exec)
    monkeypatch.setenv("GHDAG_TASK_UUID", task_uuid)
    return exec_path


def _write_minimal_config(tmp_path: Path, monkeypatch, steps: dict) -> Path:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/app", "steps": steps}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return cfg_path


# ---------------------------------------------------------------------------
# AC-9: --requires-step not specified → existing behavior unchanged
# ---------------------------------------------------------------------------


def test_run_guarded_no_requires_step_emits_on_success(capsys):
    """Without requires_step, run_guarded works exactly as before."""
    from issuesmith.engine import run_guarded

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")) as mock_emit:
        rc = run_guarded(
            "implementation",
            "fake.md",
            [],
            success_statuses=["IMPL_DONE"],
            failure_status="IMPL_FAILED",
            emit_status="IMPL_DONE",
        )

    mock_emit.assert_called_once()
    assert rc == 0


# ---------------------------------------------------------------------------
# AC-5: module-less step in config, dispatched via dispatch.main → andon(broken)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# AC-5b: doctor validates requires_declared
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# AC-2: run_guarded + requires_step: post gate fails → repair → re-eval passes → IMPL_DONE
# ---------------------------------------------------------------------------


def test_run_guarded_evaluates_accepts_after_requires_pass(capsys, fresh_repo: Path):
    """requires PASS → accepts loop runs with origin=accepts."""
    from issuesmith.engine import run_guarded

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]
    origins: list[str] = []

    def fake_loop(step_cfg, step_id, context, **kwargs):
        origins.append(kwargs.get("origin", "requires"))
        return None

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch("issuesmith.ops.dispatch.run_requires_loop", side_effect=fake_loop):
            with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
                from issuesmith.config import StepConfig
                mock_resolve.return_value = StepConfig(
                    module="",
                    requires=("lint",),
                    accepts=("tests",),
                    requires_declared=True,
                )
                rc = run_guarded(
                    "implementation",
                    "fake.md",
                    variables,
                    success_statuses=["IMPL_DONE"],
                    failure_status="IMPL_FAILED",
                    emit_status="IMPL_DONE",
                    requires_step="p1",
                )

    assert rc == 0
    assert origins == ["requires", "accepts"]
    out = capsys.readouterr().out
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"
    assert "PIPELINE_STATUS:" not in out


def test_run_guarded_with_requires_step_post_fail_no_impl_done(capsys, fresh_repo: Path):
    """Post gates fail → no IMPL_DONE emitted, exit 1."""
    from issuesmith.engine import run_guarded

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch("issuesmith.ops.dispatch.run_requires_loop", return_value=1):
            with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
                from issuesmith.config import StepConfig
                mock_resolve.return_value = StepConfig(
                    module="", requires=("lint",), requires_declared=True
                )
                rc = run_guarded(
                    "implementation",
                    "fake.md",
                    variables,
                    success_statuses=["IMPL_DONE"],
                    failure_status="IMPL_FAILED",
                    emit_status="IMPL_DONE",
                    requires_step="p1",
                )

    assert rc == 1
    out = capsys.readouterr().out
    assert "PIPELINE_STATUS:" not in out
    block = parse_reply_block(out)
    assert block is not None and block.status == "failed" and block.code == "IMPL"
    assert "IMPL_DONE" not in extract_status_values(out)


# ---------------------------------------------------------------------------
# AC-3: LLM stdout PIPELINE_STATUS: IMPL_DONE doesn't count if gates fail
# ---------------------------------------------------------------------------


    # The engine writes LLM stdout, so IMPL_DONE from LLM stdout appears
    # but the engine itself should NOT emit an additional PIPELINE_STATUS: IMPL_DONE
    # (the run_requires_loop returning 1 means we exit 1 without emitting emit_status)


# ---------------------------------------------------------------------------
# AC-7: scope_breadth gate pre_llm → LLM not invoked when scope too large
# ---------------------------------------------------------------------------


def test_scope_breadth_blocks_llm(capsys, fresh_repo: Path):
    """scope_breadth.too_large (repairable=False) → LLM not called, andon(decision)."""
    from issuesmith.engine import run_guarded
    from issuesmith.gate_registry import Violation

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]

    scope_violation = Violation(
        rule_id="scope_breadth.too_large",
        severity="fail",
        message="scope too large",
        location=None,
        auto_fixable=False,
        fix_hint=None,
    )

    execute_called = []

    def mock_execute(*args, **kwargs):
        execute_called.append(True)
        return _make_proc(0, "")

    with patch("issuesmith.engine._execute", side_effect=mock_execute):
        with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
            from issuesmith.config import StepConfig
            mock_resolve.return_value = StepConfig(
                module="",
                requires=("scope_breadth",),
                requires_declared=True,
                input_kind="issue",
            )

            scope_gate = MagicMock()
            scope_gate.check.return_value = [scope_violation]

            with patch(
                "issuesmith.engine._build_pre_gates",
                return_value={"scope_breadth": scope_gate},
            ), patch(
                "issuesmith.ops.dispatch._fetch_fresh_issue_body",
                return_value="FORGE_BODY",
            ), patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]):
                with patch("issuesmith.engine.get_forge") as mock_forge:
                    mock_forge.return_value = MagicMock()
                    with patch("issuesmith.engine._raise_andon") as mock_andon:
                        rc = run_guarded(
                            "implementation",
                            "fake.md",
                            variables,
                            success_statuses=["IMPL_DONE"],
                            failure_status="IMPL_FAILED",
                            emit_status="IMPL_DONE",
                            requires_step="p1",
                        )

    assert len(execute_called) == 0, "LLM should NOT be called when scope_breadth fails"
    assert rc == 1
    # The pre phase evaluates the body fetched from the forge, not the (absent) variable.
    assert scope_gate.check.call_args[0][0] == "FORGE_BODY"
    mock_andon.assert_called_once()
    andon_arg = mock_andon.call_args[0][1]
    assert andon_arg.kind == "decision"
    assert "split" in andon_arg.options
    assert "reject" in andon_arg.options
    captured = capsys.readouterr()
    assert "pre-LLM gate violation in step p1" in captured.out
    assert "scope too large" in captured.out
    block = parse_reply_block(captured.out)
    assert block is not None and block.status == "failed" and block.code == "IMPL"
    assert "PIPELINE_STATUS:" not in captured.out


# ---------------------------------------------------------------------------
# AC-6: base_freshness pre_llm gate auto-fixed before LLM
# ---------------------------------------------------------------------------


def test_base_freshness_fixed_before_llm(capsys, fresh_repo: Path):
    """base_freshness.behind_base → auto-fixed before LLM call."""
    from issuesmith.engine import run_guarded
    from issuesmith.gate_registry import Violation

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]

    fix_called = []

    behind_violation = Violation(
        rule_id="base_freshness.behind_base",
        severity="fail",
        message="Branch is 1 commit(s) behind origin/main",
        location=None,
        auto_fixable=True,
        fix_hint="git merge --ff-only origin/main",
    )

    class FakeFreshnessGate:
        def check(self, body, labels):
            if not fix_called:
                return [behind_violation]
            return []

        def fix(self, inp):
            fix_called.append(True)
            return inp

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch("issuesmith.ops.dispatch.run_requires_loop", return_value=None):
            with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
                from issuesmith.config import StepConfig
                mock_resolve.return_value = StepConfig(
                    module="",
                    requires=("base_freshness",),
                    requires_declared=True,
                    input_kind="worktree",
                )

                with patch(
                    "issuesmith.engine._build_pre_gates",
                    return_value={"base_freshness": FakeFreshnessGate()},
                ), patch(
                    "issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""
                ), patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]):
                    rc = run_guarded(
                        "implementation",
                        "fake.md",
                        variables,
                        success_statuses=["IMPL_DONE"],
                        failure_status="IMPL_FAILED",
                        emit_status="IMPL_DONE",
                        requires_step="p1",
                    )

    assert rc == 0
    assert fix_called, "base_freshness.fix() should have been called"


# ---------------------------------------------------------------------------
# AC-2c: max_repairs exceeded → andon(decision) with widen / split / reject
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# AC-2b: body re-fetched each evaluation → updated allow_paths
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# #3756 AC-5: derived_allow_paths block is printed before PIPELINE_STATUS
# ---------------------------------------------------------------------------


def _run_guarded_with_loop(fake_loop, fresh_repo: Path) -> int:
    from issuesmith.config import StepConfig
    from issuesmith.engine import run_guarded

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]
    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch("issuesmith.ops.dispatch.run_requires_loop", side_effect=fake_loop):
            with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
                mock_resolve.return_value = StepConfig(
                    module="", requires=("tests",), requires_declared=True
                )
                return run_guarded(
                    "implementation",
                    "fake.md",
                    variables,
                    success_statuses=["IMPL_DONE"],
                    failure_status="IMPL_FAILED",
                    emit_status="IMPL_DONE",
                    requires_step="p1",
                )


def test_run_guarded_prints_derived_allow_paths_before_status(capsys, fresh_repo: Path):
    def fake_loop(step_cfg, step_id, context, **kwargs):
        context["derived_allow_paths"] = "tests/test_a.py\ntests/test_b.py"
        return None

    rc = _run_guarded_with_loop(fake_loop, fresh_repo)

    assert rc == 0
    out = capsys.readouterr().out
    block = "derived_allow_paths:\n  - tests/test_a.py\n  - tests/test_b.py\n"
    assert block in out
    assert out.index(block) < out.index("```ghdag")


def test_run_guarded_no_derived_block_when_empty(capsys, fresh_repo: Path):
    rc = _run_guarded_with_loop(lambda *a, **k: None, fresh_repo)

    assert rc == 0
    out = capsys.readouterr().out
    assert "derived_allow_paths" not in out
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"


# ---------------------------------------------------------------------------
# #4304: HEAD advanced past base → requires loop despite LLM non-zero exit
# ---------------------------------------------------------------------------


def _run_guarded_with_llm_rc(
    fresh_repo: Path, llm_rc: int, track_loop: list, stdout: str = "",
) -> int:
    from issuesmith.config import StepConfig
    from issuesmith.engine import run_guarded

    variables = [
        "issue_number=42",
        "base_branch=main",
        f"worktree_path={fresh_repo}",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
    ]
    with patch("issuesmith.engine._run_emit_order", return_value=(llm_rc, stdout)):
        with patch(
            "issuesmith.ops.dispatch.run_requires_loop",
            side_effect=lambda *a, **k: track_loop.append(True),
        ):
            with patch("issuesmith.ops.dispatch.resolve_step_config") as mock_resolve:
                mock_resolve.return_value = StepConfig(
                    module="", requires=("lint",), requires_declared=True
                )
                return run_guarded(
                    "implementation",
                    "fake.md",
                    variables,
                    success_statuses=["IMPL_DONE"],
                    failure_status="IMPL_FAILED",
                    emit_status="IMPL_DONE",
                    requires_step="p1",
                )


def test_run_guarded_head_advanced_proceeds_to_requires_despite_llm_failure(
    capsys, fresh_repo: Path,
):
    """LLM rc != 0 but HEAD ahead of base → requires loop runs."""
    _git(fresh_repo, "checkout", "-b", "feat/impl")
    (fresh_repo / "extra.txt").write_text("x\n", encoding="utf-8")
    _git(fresh_repo, "add", "extra.txt")
    _git(fresh_repo, "commit", "-m", "impl work")

    loop_called: list[bool] = []
    rc = _run_guarded_with_llm_rc(fresh_repo, 124, loop_called)

    assert loop_called, "requires loop should run when HEAD advanced"
    assert rc == 0
    out = capsys.readouterr().out
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"


def test_run_guarded_head_not_advanced_exits_on_llm_failure(fresh_repo: Path):
    """LLM rc != 0 and HEAD unchanged → early exit, no requires loop."""
    loop_called: list[bool] = []
    rc = _run_guarded_with_llm_rc(fresh_repo, 1, loop_called)

    assert not loop_called
    assert rc == 1


def test_run_guarded_wip_only_head_does_not_proceed_to_requires(fresh_repo: Path):
    """Refs #7402 AC6 — WIP-only HEAD advance does not open the requires loop."""
    _git(fresh_repo, "checkout", "-b", "feat/impl")
    (fresh_repo / "wip.txt").write_text("w\n", encoding="utf-8")
    _git(fresh_repo, "add", "wip.txt")
    _git(
        fresh_repo,
        "-c",
        "user.name=issuesmith",
        "-c",
        "user.email=issuesmith@localhost",
        "commit",
        "-m",
        "wip preserved\n\nIssuesmith-Wip: true\n",
    )
    loop_called: list[bool] = []
    rc = _run_guarded_with_llm_rc(fresh_repo, 1, loop_called)
    assert not loop_called
    assert rc == 1


# ---------------------------------------------------------------------------
# #4530: explicit failure report is not overridden by HEAD-ahead
# ---------------------------------------------------------------------------


def test_run_guarded_explicit_failure_not_overridden_by_head_ahead(
    capsys, fresh_repo: Path,
):
    """Order reports IMPL_FAILED on a standalone line → no requires loop, rc 1."""
    _git(fresh_repo, "checkout", "-b", "feat/impl")
    (fresh_repo / "extra.txt").write_text("x\n", encoding="utf-8")
    _git(fresh_repo, "add", "extra.txt")
    _git(fresh_repo, "commit", "-m", "version bump only")

    loop_called: list[bool] = []
    rc = _run_guarded_with_llm_rc(
        fresh_repo, 1, loop_called,
        stdout=(
            "cannot implement\n"
            "```ghdag\n"
            "status: failed\n"
            "code: IMPL\n"
            "```\n"
        ),
    )

    assert not loop_called, "requires loop must not run on explicit failure"
    assert rc == 1
    captured = capsys.readouterr()
    assert parse_reply_block(captured.out) is None
    assert "IMPL_DONE" not in extract_status_values(captured.out)
    assert (
        "order reported failure (IMPL_FAILED); not overriding with HEAD-ahead"
        in captured.err
    )


def test_run_emit_order_failure_writes_single_failed_block(capsys):
    """Refs #7553 AC3 — engine-emit validation failure emits one failed reply block."""
    from issuesmith import engine

    with patch("issuesmith.engine._render_template", return_value=""):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(returncode=1, stdout="contract breach\n"),
        ):
            rc, _ = engine._run_emit_order(
                "implementation", "fake.md", [], "IMPL_FAILED",
            )
    out = capsys.readouterr().out
    assert rc == 1
    block = parse_reply_block(out)
    assert block is not None and block.status == "failed" and block.code == "IMPL"
    assert "PIPELINE_STATUS:" not in out


def test_run_guarded_emit_success_writes_single_ok_block(capsys):
    """Refs #7553 AC3 — engine-emit success emits one ok reply block."""
    from issuesmith.engine import run_guarded

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        rc = run_guarded(
            "implementation",
            "fake.md",
            [],
            success_statuses=["IMPL_DONE"],
            failure_status="IMPL_FAILED",
            emit_status="IMPL_DONE",
        )
    out = capsys.readouterr().out
    assert rc == 0
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"
    assert "PIPELINE_STATUS:" not in out


def test_build_pre_gates_includes_external_pre_llm_gate(tmp_path: Path, monkeypatch):
    from issuesmith.config import StepConfig
    from issuesmith.engine import _build_pre_gates

    mod_name = "mypkg_gates_prellm"
    gate_ref = f"{mod_name}:MY_GATE"
    (tmp_path / f"{mod_name}.py").write_text(
        """
from issuesmith.gates import GateEntry

class _G:
    def check(self, body, labels):
        return []

MY_GATE = GateEntry(
    input_kind="worktree",
    build=lambda ctx: _G(),
    pre_llm=True,
)
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    step_cfg = StepConfig(
        module="",
        requires=(gate_ref,),
        input_kind="worktree",
        requires_declared=True,
    )
    gates = _build_pre_gates(
        step_cfg,
        {"worktree_path": str(tmp_path), "allow_paths": "- x.py", "base_branch": "main"},
    )
    assert gate_ref in gates


# ---------------------------------------------------------------------------
# #9807: run-guarded evaluates declared gates without --requires-step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("requires_step_flag", [False, True], ids=["no_flag", "with_flag"])
def test_declared_gate_blocks_with_and_without_requires_step(
    tmp_path: Path,
    monkeypatch,
    fresh_repo: Path,
    capsys,
    requires_step_flag: bool,
):
    """Refs #9807 AC1 — declared step gates run with or without --requires-step."""
    from issuesmith.engine import main as engine_main

    _write_minimal_config(
        tmp_path,
        monkeypatch,
        {
            "p1": {
                "requires": ["lint"],
                "input_kind": "worktree",
            },
        },
    )
    _write_task_exec(tmp_path, monkeypatch, step_name="p1")
    template = tmp_path / "order.md"
    template.write_text("static", encoding="utf-8")

    loop_calls: list[bool] = []

    argv = [
        "run-guarded",
        "implementation",
        str(template),
        "--success",
        "IMPL_DONE",
        "--failure-status",
        "IMPL_FAILED",
        "--emit-status",
        "IMPL_DONE",
        f"worktree_path={fresh_repo}",
        "base_branch=main",
        "allow_paths=- README.md",
        "workflow_name=issuesmith",
        "issue_number=42",
    ]
    if requires_step_flag:
        argv.extend(["--requires-step", "p1"])

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch(
            "issuesmith.ops.dispatch.run_requires_loop",
            side_effect=lambda *a, **k: loop_calls.append(True) or 1,
        ):
            rc = engine_main(argv)

    assert loop_calls == [True]
    assert rc == 1
    out = capsys.readouterr().out
    block = parse_reply_block(out)
    assert block is not None and block.status == "failed" and block.code == "IMPL"


def test_order_of_undeclared_step_runs_without_gates(
    tmp_path: Path, monkeypatch, fresh_repo: Path, capsys
):
    """Refs #9807 AC2 — unknown task step name skips gate evaluation."""
    from issuesmith.engine import main as engine_main

    _write_minimal_config(tmp_path, monkeypatch, {})
    _write_task_exec(tmp_path, monkeypatch, step_name="orphan_step")
    template = tmp_path / "order.md"
    template.write_text("static", encoding="utf-8")
    loop_calls: list[bool] = []

    with patch("issuesmith.engine._run_emit_order", return_value=(0, "")):
        with patch(
            "issuesmith.ops.dispatch.run_requires_loop",
            side_effect=lambda *a, **k: loop_calls.append(True) or 1,
        ):
            rc = engine_main(
                [
                    "run-guarded",
                    "implementation",
                    str(template),
                    "--success",
                    "IMPL_DONE",
                    "--failure-status",
                    "IMPL_FAILED",
                    "--emit-status",
                    "IMPL_DONE",
                    f"worktree_path={fresh_repo}",
                    "base_branch=main",
                    "issue_number=42",
                ]
            )

    assert not loop_calls
    assert rc == 0
    block = parse_reply_block(capsys.readouterr().out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"


@pytest.mark.parametrize(
    ("requires_step",),
    [("p9",), ("other",)],
    ids=["unknown_id", "mismatched_declared_step"],
)
def test_requires_step_cannot_name_another_step(
    tmp_path: Path, monkeypatch, fresh_repo: Path, requires_step: str
):
    """Refs #9807 AC3 — invalid --requires-step does not invoke the LLM."""
    from issuesmith.engine import main as engine_main

    _write_minimal_config(
        tmp_path,
        monkeypatch,
        {
            "p1": {"requires": ["lint"], "input_kind": "worktree"},
            "other": {"requires": ["lint"], "input_kind": "worktree"},
        },
    )
    _write_task_exec(tmp_path, monkeypatch, step_name="p1")
    template = tmp_path / "order.md"
    template.write_text("static", encoding="utf-8")
    execute_calls: list[bool] = []

    with patch(
        "issuesmith.engine._execute",
        side_effect=lambda *a, **k: execute_calls.append(True) or _make_proc(0, ""),
    ):
        rc = engine_main(
            [
                "run-guarded",
                "implementation",
                str(template),
                "--success",
                "IMPL_DONE",
                "--failure-status",
                "IMPL_FAILED",
                f"worktree_path={fresh_repo}",
                "base_branch=main",
                "--requires-step",
                requires_step,
            ]
        )

    assert not execute_calls
    assert rc != 0


_GATED_STEP_MODULE = "issuesmith_test_run_guarded_nested"


def test_order_inside_step_module_leaves_gates_to_dispatch(
    tmp_path: Path, monkeypatch, fresh_repo: Path
):
    """Refs #9807 AC4 — nested run_guarded does not double-evaluate requires."""
    from issuesmith.engine import run_guarded
    from issuesmith.ops import dispatch

    _write_minimal_config(
        tmp_path,
        monkeypatch,
        {
            "nested": {
                "module": _GATED_STEP_MODULE,
                "requires": ["lint"],
                "input_kind": "worktree",
            },
        },
    )

    loop_calls: list[bool] = []

    nested_template = tmp_path / "nested.md"
    nested_template.write_text("nested", encoding="utf-8")
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)

    def run(ctx, step):  # noqa: ARG001
        from issuesmith.contract import StepResult

        with patch("issuesmith.engine._run_guarded_order", return_value=(0, "")):
            run_guarded(
                "implementation",
                str(nested_template),
                [f"worktree_path={fresh_repo}", "base_branch=main"],
                success_statuses=["IMPL_DONE"],
                failure_status="IMPL_FAILED",
            )
        return StepResult(status="done", markers=["IMPL_DONE"])

    mod = types.ModuleType(_GATED_STEP_MODULE)
    mod.run = run
    monkeypatch.setitem(sys.modules, _GATED_STEP_MODULE, mod)

    with patch("issuesmith.ops.dispatch.get_forge", return_value=MagicMock()):
        with patch(
            "issuesmith.ops.dispatch.run_requires_loop",
            side_effect=lambda *a, **k: loop_calls.append(True) or None,
        ):
            rc = dispatch.main(
                [
                    "nested",
                    f"worktree_path={fresh_repo}",
                    "base_branch=main",
                    "issue_number=42",
                    "workflow_name=issuesmith",
                ]
            )

    assert rc == 0
    assert len(loop_calls) == 1


def test_exit_override_ignores_commits_already_on_origin(tmp_path: Path):
    """Refs #9807 AC5 — only commits past origin/<base> override a failed exit."""
    from issuesmith.engine import OrderRun

    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "t@t.com")
    _git(origin, "config", "user.name", "T")
    (origin / "README.md").write_text("hi\n", encoding="utf-8")
    _git(origin, "add", "README.md")
    _git(origin, "commit", "-m", "on origin")

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "config", "user.email", "t@t.com")
    _git(clone, "config", "user.name", "T")

    on_origin = OrderRun(1, "PIPELINE_STATUS: IMPL_FAILED\n", ("IMPL_FAILED",))
    assert not on_origin.exit_overridden(clone, "main")

    (clone / "local.txt").write_text("x\n", encoding="utf-8")
    _git(clone, "add", "local.txt")
    _git(clone, "commit", "-m", "ahead of origin")
    ahead = OrderRun(1, "", ())
    assert ahead.exit_overridden(clone, "main")
