"""Rehearse check_of step flows against a temporary forge and worktree."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory
from typing import Iterator, Literal

import yaml
from ghdag.config import load_project_config
from ghdag.dag import split_reply_block
from ghdag.forge import LocalForge, get_forge

from issuesmith import env as env_vars
from issuesmith.andon import AndonRecord, list_open
from issuesmith.config import (
    IssuesmithConfig,
    StepConfig,
    current_config_path,
    get_config,
    isolated_config_cache,
    load_config,
)
from issuesmith.engine import scripted_replies
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count
from issuesmith.gates import GateEntry
from issuesmith.ops.redo_check import run_check

ScenarioKind = Literal["pass", "fail"]
Outcome = Literal["passed", "rejected"]
_REHEARSE_SCENARIOS: tuple[ScenarioKind, ScenarioKind] = ("pass", "fail")

_WORKFLOW_NAME = "issuesmith"
_REHEARSE_BRANCH = "issuesmith-rehearse"


@dataclass(frozen=True)
class _RehearseGate:
    violations: tuple[Violation, ...]

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        return list(self.violations)


_REHEARSE_PASS_GATE = GateEntry(
    input_kind="worktree",
    build=lambda _ctx: _RehearseGate(()),
    repairable=True,
)

_REHEARSE_FAIL_GATE = GateEntry(
    input_kind="worktree",
    build=lambda _ctx: _RehearseGate(
        (
            Violation(
                rule_id="rehearse.scenario_fail",
                severity="fail",
                message="rehearse fail",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            ),
        )
    ),
    repairable=True,
)


@dataclass(frozen=True)
class ScenarioResult:
    step_id: str
    scenario: ScenarioKind
    expected: Outcome
    actual: str
    matched: bool
    skipped_gates: tuple[str, ...]
    detail: str


def _check_of_step_ids(cfg: IssuesmithConfig) -> tuple[str, ...]:
    return tuple(step_id for step_id, conf in cfg.steps.items() if conf.check_of)


def _skipped_gates(step_cfg: StepConfig) -> tuple[str, ...]:
    keep = frozenset({"review", "ac_complete"})
    seen: set[str] = set()
    out: list[str] = []
    for gate_id in (*step_cfg.requires, *step_cfg.accepts):
        if gate_id in keep or gate_id in seen:
            continue
        seen.add(gate_id)
        out.append(gate_id)
    return tuple(out)


def _unsupported_pair(
    step_id: str, step_cfg: StepConfig, *, detail: str
) -> tuple[ScenarioResult, ScenarioResult]:
    skipped = _skipped_gates(step_cfg)
    out: list[ScenarioResult] = []
    scenarios: tuple[tuple[ScenarioKind, Outcome], ...] = (
        ("pass", "passed"),
        ("fail", "rejected"),
    )
    for scenario, expected in scenarios:
        out.append(
            ScenarioResult(
                step_id=step_id,
                scenario=scenario,
                expected=expected,
                actual="unsupported",
                matched=False,
                skipped_gates=skipped,
                detail=detail,
            )
        )
    return out[0], out[1]


def _issue_body(unchecked: bool) -> str:
    ac = get_config().sections["acceptance_criteria"]
    mark = " " if unchecked else "x"
    return f"## {ac}\n\n- [{mark}] item one\n"


def _scripted_key(step_cfg: StepConfig) -> str:
    review = step_cfg.review
    if review is None:
        raise ValueError("review config required")
    return f"{review.role}:{Path(review.template).name}"


def _scripted_stdout(step_cfg: StepConfig, scenario: ScenarioKind) -> str:
    review = step_cfg.review
    if review is None:
        raise ValueError("review config required")
    if scenario == "pass":
        return f"```ghdag\nstatus: ok\ncode: {review.success_status}\n```\n"
    return (
        f"```ghdag\nstatus: failed\n"
        f"code: {review.failure_status}\n"
        f"problems:\n  - rehearse fail\n"
        "```\n"
    )


def _format_andon_piece(andon: AndonRecord) -> str:
    summary = andon.summary[:200]
    return f"kind={andon.kind} rule_id={andon.rule_id or '-'} summary={summary}"


def _unexpected_andons_detail(new_andons: list[AndonRecord]) -> str:
    pieces = "; ".join(_format_andon_piece(a) for a in new_andons)
    return f"unexpected andons: {len(new_andons)}: {pieces}"


def _review_template_context(step_cfg: StepConfig) -> dict[str, str]:
    review = step_cfg.review
    if review is None:
        raise ValueError("review config required")
    path = get_config().paths.template_dir / review.template
    text = path.read_text(encoding="utf-8")
    return {name: "" for name in Template(text).get_identifiers()}


def _observed_actual(
    *,
    exit_code: int,
    stdout: str,
    new_andons: list[AndonRecord],
    issue_number: int,
    scenario: ScenarioKind,
    check_only: bool,
) -> tuple[str, str]:
    if new_andons:
        return "error", _unexpected_andons_detail(new_andons)
    if exit_code != 0:
        return "error", f"run_check exited {exit_code}"
    try:
        _, block = split_reply_block(stdout)
    except Exception as exc:
        return "error", f"reply block parse failed: {exc}"
    if block is None:
        return "error", "reply block missing"
    if check_only:
        if block.status == "ok":
            if scenario == "pass":
                return "passed", "no accepts"
            return "error", "expected rejected reply but got ok"
        if block.status == "rejected":
            if scenario == "fail":
                return "rejected", "no accepts"
            return "error", "expected pass but review rejected"
        return "error", f"unexpected reply status {block.status!r}"
    forge = get_forge()
    body = str(forge.issue_get(issue_number, fields=["body"]).get("body") or "")
    unchecked = get_unchecked_count(body)
    if block.status == "ok":
        if scenario == "pass" and unchecked == 0:
            return "passed", ""
        if scenario == "fail":
            return "error", "expected rejected reply but got ok"
        return "error", f"acceptance criteria still unchecked ({unchecked})"
    if block.status == "rejected":
        if scenario == "fail" and unchecked >= 1:
            return "rejected", ""
        if scenario == "pass":
            return "error", "expected pass but review rejected"
        return "error", "acceptance criteria unexpectedly checked"
    return "error", f"unexpected reply status {block.status!r}"


def _git_run(*args: str, cwd: Path) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git failed").strip()
        raise RuntimeError(err)


def _init_repo(worktree: Path, origin: Path) -> None:
    worktree.mkdir(parents=True, exist_ok=True)
    _git_run("init", "-q", "-b", "main", cwd=worktree)
    _git_run("config", "user.email", "rehearse@test", cwd=worktree)
    _git_run("config", "user.name", "rehearse", cwd=worktree)
    (worktree / "README.md").write_text("init\n", encoding="utf-8")
    _git_run("add", "README.md", cwd=worktree)
    _git_run("commit", "-q", "-m", "init", cwd=worktree)
    if origin.exists():
        shutil.rmtree(origin)
    proc = subprocess.run(
        ["git", "clone", "--bare", str(worktree), str(origin)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "bare clone failed").strip())
    _git_run("remote", "add", "origin", str(origin), cwd=worktree)


def _prepare_branch(worktree: Path) -> None:
    _git_run("fetch", "-q", "origin", cwd=worktree)
    _git_run("checkout", "-q", "-b", _REHEARSE_BRANCH, cwd=worktree)
    (worktree / "REHEARSE.md").write_text("rehearse\n", encoding="utf-8")
    _git_run("add", "REHEARSE.md", cwd=worktree)
    _git_run("commit", "-q", "-m", "rehearse", cwd=worktree)


def _write_rehearsal_project_config(
    project: object, root: Path, forge_root: Path
) -> None:
    data: dict[str, object] = {}
    for field in dataclasses.fields(project):  # type: ignore[arg-type]
        key = field.name
        value = getattr(project, key)
        if value is None:
            continue
        if isinstance(value, tuple):
            if not value:
                continue
            value = [str(v) for v in value]
        elif isinstance(value, Path):
            value = str(value)
        data[key] = value
    data["forge"] = "local"
    data["forge_root"] = str(forge_root)
    target = root / ".ghdag" / "config.yml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=True), encoding="utf-8")


@contextmanager
def _rehearsal_scope(
    *,
    config_path: Path,
    root: Path,
    forge_root: Path,
) -> Iterator[None]:
    project = load_project_config()
    _write_rehearsal_project_config(project, root, forge_root)
    with (
        contextlib.chdir(root),
        env_vars.scoped({env_vars.CONFIG: str(config_path)}),
        isolated_config_cache(),
    ):
        selected = load_project_config()
        if (
            selected.forge != "local"
            or selected.forge_root is None
            or Path(selected.forge_root) != forge_root
            or not isinstance(get_forge(), LocalForge)
        ):
            raise RuntimeError(
                "rehearsal could not select the temporary local forge from "
                ".ghdag/config.yml; the process environment selects another forge"
            )
        yield


def _run_scenario(
    *,
    step_id: str,
    step_cfg: StepConfig,
    scenario: ScenarioKind,
    worktree: Path,
    check_only: bool,
) -> ScenarioResult:
    expected: Outcome = "passed" if scenario == "pass" else "rejected"
    skipped = _skipped_gates(step_cfg)
    cfg = get_config()
    forge = get_forge()
    issue_number = int(
        forge.issue_create(cfg.repo, _issue_body(unchecked=True))
    )
    if check_only:
        gate_name = (
            "_REHEARSE_PASS_GATE" if scenario == "pass" else "_REHEARSE_FAIL_GATE"
        )
        narrow = replace(
            step_cfg,
            requires=(f"issuesmith.ops.rehearse:{gate_name}",),
            accepts=(),
            recheck=(),
        )
        context = {
            "issue_number": str(issue_number),
            "workflow_name": _WORKFLOW_NAME,
            "base_branch": "main",
            "worktree_path": str(worktree),
        }
    else:
        narrow = replace(
            step_cfg,
            requires=("review",),
            accepts=("ac_complete",) if "ac_complete" in step_cfg.accepts else (),
            recheck=(),
        )
        context = {
            **_review_template_context(step_cfg),
            "issue_number": str(issue_number),
            "workflow_name": _WORKFLOW_NAME,
            "base_branch": "main",
            "worktree_path": str(worktree),
            "branch": _REHEARSE_BRANCH,
        }
    andons_before = {a.id for a in list_open(forge)}
    buf = StringIO()
    prior_stdout = sys.stdout
    try:
        sys.stdout = buf
        if check_only:
            exit_code = run_check(step_id, narrow, context, record_findings=False)
        else:
            scripted = {_scripted_key(step_cfg): _scripted_stdout(step_cfg, scenario)}
            with scripted_replies(scripted):
                exit_code = run_check(step_id, narrow, context, record_findings=False)
    finally:
        sys.stdout = prior_stdout
    new_andons = [a for a in list_open(forge) if a.id not in andons_before]
    actual, detail = _observed_actual(
        exit_code=exit_code,
        stdout=buf.getvalue(),
        new_andons=new_andons,
        issue_number=issue_number,
        scenario=scenario,
        check_only=check_only,
    )
    matched = actual == expected
    return ScenarioResult(
        step_id=step_id,
        scenario=scenario,
        expected=expected,
        actual=actual,
        matched=matched,
        skipped_gates=skipped,
        detail=detail,
    )


def rehearse_check_steps(config_path: Path | None) -> tuple[ScenarioResult, ...]:
    """Evaluate PASS/FAIL scenarios for each configured check_of step."""
    config_file = (
        config_path.resolve() if config_path is not None else current_config_path()
    )
    targets = _check_of_step_ids(load_config(config_file))
    if not targets:
        return ()

    results: list[ScenarioResult] = []
    with TemporaryDirectory(prefix="issuesmith-rehearse-") as tmp:
        root = Path(tmp)
        forge_root = root / "forge"
        forge_root.mkdir()
        worktree = root / "repo"
        origin = root / "origin.git"
        try:
            with _rehearsal_scope(
                config_path=config_file, root=root, forge_root=forge_root
            ):
                _init_repo(worktree, origin)
                _prepare_branch(worktree)
                cfg = get_config()
                for step_id in targets:
                    step_cfg = cfg.steps[step_id]
                    if "review" in step_cfg.requires:
                        if step_cfg.review is None:
                            pair = _unsupported_pair(
                                step_id,
                                step_cfg,
                                detail=f"steps.{step_id}.review is not configured",
                            )
                            results.extend(pair)
                            continue
                        for scenario in _REHEARSE_SCENARIOS:
                            results.append(
                                _run_scenario(
                                    step_id=step_id,
                                    step_cfg=step_cfg,
                                    scenario=scenario,
                                    worktree=worktree,
                                    check_only=False,
                                )
                            )
                        continue
                    if step_cfg.accepts:
                        pair = _unsupported_pair(
                            step_id,
                            step_cfg,
                            detail="check-only step with accepts is not rehearsed",
                        )
                        results.extend(pair)
                        continue
                    for scenario in _REHEARSE_SCENARIOS:
                        results.append(
                            _run_scenario(
                                step_id=step_id,
                                step_cfg=step_cfg,
                                scenario=scenario,
                                worktree=worktree,
                                check_only=True,
                            )
                        )
        except RuntimeError as exc:
            results.append(
                ScenarioResult(
                    step_id=targets[0],
                    scenario="pass",
                    expected="passed",
                    actual="error",
                    matched=False,
                    skipped_gates=(),
                    detail=str(exc),
                )
            )
            results.append(
                ScenarioResult(
                    step_id=targets[0],
                    scenario="fail",
                    expected="rejected",
                    actual="error",
                    matched=False,
                    skipped_gates=(),
                    detail=str(exc),
                )
            )
    return tuple(results)
