"""Ghdag redo helpers: environment, check steps, and result sections."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import sys
import traceback
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from issuesmith import env as env_vars
from issuesmith.config import StepConfig

logger = logging.getLogger(__name__)

_REDO_FENCE = "issuesmith-redo"
_FENCE_CLOSE_LINE = re.compile(r"^```[ \t]*$", re.MULTILINE)

ProgressOutcome = Literal["continue", "oscillation", "limit"]


@dataclass(frozen=True)
class RedoEnv:
    attempt: int
    reason_path: Path | None
    previous_result: Path | None


@dataclass(frozen=True)
class ProgressVerdict:
    outcome: ProgressOutcome
    no_progress: int


def _optional_path(value: str | None) -> Path | None:
    return Path(value) if value else None


def read_redo_env(environ: Mapping[str, str] | None = None) -> RedoEnv | None:
    """Read the redo launch variables; ``None`` means the process environment."""
    raw_attempt = env_vars.redo_attempt(environ)
    if not raw_attempt:
        return None
    return RedoEnv(
        attempt=int(raw_attempt),
        reason_path=_optional_path(env_vars.redo_reason_path(environ)),
        previous_result=_optional_path(env_vars.redo_previous_result(environ)),
    )


def judge_progress(
    prev_fps: frozenset[tuple[str, str, str]] | None,
    cur_fps: frozenset[tuple[str, str, str]],
    prev_no_progress: int,
    repair_max: int,
) -> ProgressVerdict:
    """Compare blocking fingerprints between redo attempts (shared with requires loop)."""
    if prev_fps is not None and cur_fps and prev_fps.issubset(cur_fps):
        return ProgressVerdict("oscillation", prev_no_progress)
    if prev_fps is not None and cur_fps < prev_fps:
        no_progress = 0
    elif prev_fps is not None:
        no_progress = prev_no_progress + 1
    else:
        no_progress = prev_no_progress
    if no_progress >= repair_max:
        return ProgressVerdict("limit", no_progress)
    return ProgressVerdict("continue", no_progress)


def write_redo_section(sink: object, payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    text = f"\n```{_REDO_FENCE}\n{line}\n```\n"
    write = getattr(sink, "write", None)
    if not callable(write):
        raise TypeError("sink must support write()")
    write(text)
    flush = getattr(sink, "flush", None)
    if callable(flush):
        flush()


def _find_redo_fence_close(text: str, inner_start: int) -> int:
    match = _FENCE_CLOSE_LINE.search(text, inner_start)
    if match is None:
        return -1
    return match.start()


def read_redo_section(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    start = 0
    while True:
        idx = text.find(f"```{_REDO_FENCE}", start)
        if idx < 0:
            return None
        inner = idx + len(f"```{_REDO_FENCE}")
        if inner < len(text) and text[inner] == "\n":
            inner += 1
        close = _find_redo_fence_close(text, inner)
        if close < 0:
            return None
        block = text[inner:close].strip()
        try:
            loaded = json.loads(block)
        except json.JSONDecodeError:
            return None
        if isinstance(loaded, dict):
            return loaded
        start = close + 3


def fingerprint_triple(fp: tuple[str, str, str]) -> list[str]:
    return [fp[0], fp[1], fp[2]]


def _fingerprint_set(rows: object) -> frozenset[tuple[str, str, str]]:
    out = [
        (str(row[0]), str(row[1]), str(row[2]))
        for row in (rows if isinstance(rows, (list, tuple)) else [])
        if isinstance(row, (list, tuple)) and len(row) == 3
    ]
    return frozenset(out)


def _payload_int(payload: dict, key: str) -> int:
    try:
        return max(0, int(payload.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _read_previous_payload() -> dict | None:
    redo = read_redo_env()
    if redo is None or redo.previous_result is None:
        return None
    if not redo.previous_result.is_file():
        return None
    return read_redo_section(redo.previous_result)


def _worktree_state(worktree: str) -> tuple[str, str] | None:
    """Snapshot of HEAD and worktree content; ``None`` when there is no worktree."""
    if not worktree:
        return None

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", worktree, *args],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise OSError(
                proc.stderr.decode("utf-8", "replace").strip()
                or f"git {args[0]} exited {proc.returncode}"
            )
        return proc.stdout.decode("utf-8", "replace")

    try:
        head = _git("rev-parse", "HEAD").strip()
        status = _git("status", "--porcelain=v1", "--untracked-files=all")
        diff = _git("diff", "HEAD", "--binary")
    except OSError as exc:
        logger.warning(
            "worktree %s: git state could not be read; treating it as changed: %s",
            worktree,
            exc,
        )
        return ("?", uuid.uuid4().hex)
    return (head, hashlib.sha256((status + diff).encode("utf-8")).hexdigest())


def run_check(
    step_id: str,
    step_cfg: StepConfig,
    context: dict[str, str],
    *,
    record_findings: bool = True,
) -> int:
    """Evaluate a check_of step once; reject for ghdag redo or raise andon."""
    from dataclasses import replace

    from issuesmith.andon import AndonRecord
    from issuesmith.andon import raise_step_andon as raise_andon
    from issuesmith.engine import write_reply_block
    from issuesmith.forge import get_forge
    from issuesmith.gate_registry import Violation
    from issuesmith.gates import ENVIRONMENT_RULE_IDS, GateBuildError
    from issuesmith.gates.base import ContractInput
    from issuesmith.ops.dispatch import (
        MAX_AUTO_FIX_ROUNDS,
        WAIVABLE_AT_AUTO_FIX_LIMIT,
        build_andon_options,
        build_requires_gates,
        collect_flaky_test_cases,
        emit_preexisting_failure_blocks,
        fetch_fresh_issue_body,
        fingerprints_oscillate,
        get_issue_labels,
        get_preexisting_rule_ids,
        is_violation_repairable,
        make_andon_facts,
        merge_derived_allow_paths,
        merge_findings,
        print_derived_allow_paths,
        record_flaky_from_gates,
        record_preexisting_violations,
        record_requires_metrics,
        record_review_reverts,
        resolve_requires_gate_ids,
        violation_fingerprint,
        violation_source_gate,
        workflow_name,
    )
    from issuesmith.repair import apply_auto_fixes, evaluate_requires

    eval_context = dict(context)
    body = fetch_fresh_issue_body(context)
    if body:
        try:
            from issuesmith.context_hook import parse_issue_metadata

            metadata = parse_issue_metadata(body)
            ap_raw = metadata.get("allow_paths", [])
            if isinstance(ap_raw, list) and ap_raw:
                eval_context["allow_paths"] = "\n".join(f"- {p}" for p in ap_raw)
        except Exception as exc:
            logger.warning(
                "issue %s: reading allow_paths from issue metadata failed; keeping the context value: %s",
                context.get("issue_number"),
                exc,
            )

    issue_num = int(eval_context.get("issue_number") or "0")
    workflow = workflow_name(eval_context)
    labels = get_issue_labels(context)

    prev_payload = _read_previous_payload()
    if prev_payload is not None:
        carried = str(prev_payload.get("previous_findings") or "")
        if carried:
            eval_context["previous_findings"] = carried

    def _raise_broken(summary: str, *, trigger: str = "gate_error") -> int:
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="broken",
            issue=issue_num,
            step=step_id,
            summary=summary,
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger=trigger,
            ),
        )
        raise_andon(get_forge(), full)
        return 1

    from issuesmith.resume_findings import (
        clear_check_findings,
        head_of,
        record_check_findings,
    )

    def _record(violations: list[Violation]) -> None:
        if record_findings:
            record_check_findings(
                issue_num,
                step_id,
                step_cfg.check_of or "",
                head_of(context.get("worktree_path", "")),
                violations,
            )

    def _write_pass(*, evaluated: bool = False) -> None:
        if record_findings:
            clear_check_findings(issue_num, step_id)
            if evaluated:
                record_requires_metrics("requires_check", step_id, issue_num)
                print_derived_allow_paths(context)
        write_reply_block(outcome="ok", code=f"{step_id.upper()}_PASS")

    blocking: list[Violation] = []
    gates_map: dict[str, object] = {}
    last_result = None

    req_ids, _head, _incl_recheck = resolve_requires_gate_ids(
        step_cfg,
        eval_context,
        origin="requires",
        initial_head=None,
    )
    has_accepts = bool(step_cfg.accepts)
    if not req_ids and not has_accepts:
        _write_pass()
        return 0

    def _on_gate_error(result) -> int:
        gate_exc = result.gate_error
        summary = (
            f"requires gate raised exception in step {step_id}: "
            f"{result.gate_error_id}: {type(gate_exc).__name__}: {gate_exc}"
        )
        tb = gate_exc.__traceback__
        evidence = (
            "".join(traceback.format_list(traceback.extract_tb(tb)[-3:]))
            if tb is not None
            else ""
        )
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="broken",
            issue=issue_num,
            step=step_id,
            summary=summary,
            evidence=evidence,
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="gate_error",
            ),
        )
        raise_andon(get_forge(), full)
        return 1

    auto_fix_rounds = 0

    def _run_auto_fix_loop(
        cur_blocking: list[Violation],
        *,
        inp: ContractInput,
    ) -> tuple[list[Violation], bool]:
        nonlocal auto_fix_rounds
        worktree = context.get("worktree_path", "")
        while cur_blocking:
            has_auto_fixable = any(v.auto_fixable for v in cur_blocking)
            if has_auto_fixable and auto_fix_rounds >= MAX_AUTO_FIX_ROUNDS:
                waived = [
                    v
                    for v in cur_blocking
                    if v.auto_fixable and v.rule_id in WAIVABLE_AT_AUTO_FIX_LIMIT
                ]
                demoted = [
                    replace(v, auto_fixable=False, fix_hint=None)
                    for v in cur_blocking
                    if v.auto_fixable and v.rule_id not in WAIVABLE_AT_AUTO_FIX_LIMIT
                ]
                kept = [v for v in cur_blocking if not v.auto_fixable]
                cur_blocking = [*kept, *demoted]
                if waived:
                    cur_blocking = [v for v in cur_blocking if v not in waived]
            elif has_auto_fixable:
                assert last_result is not None
                merged = replace(last_result, blocking=cur_blocking)
                before = _worktree_state(worktree)
                merged, inp = apply_auto_fixes(merged, gates_map, inp)
                after = _worktree_state(worktree)
                auto_fix_rounds += 1
                if before is not None and before != after:
                    logger.debug(
                        "step %s: auto-fix round %d changed the worktree; evaluating again",
                        step_id,
                        auto_fix_rounds,
                    )
                    return [], True
                cur_blocking = list(merged.blocking)
                continue
            break
        return cur_blocking, False

    def _evaluate_gate_ids(gate_ids: tuple[str, ...], eval_body: str) -> int | None:
        nonlocal last_result
        try:
            gates = build_requires_gates(gate_ids, eval_context, step_id)
        except GateBuildError as exc:
            return _raise_broken(f"gate could not be built in step {step_id}: {exc}")

        gates_map.update(gates)
        preexisting_ids = get_preexisting_rule_ids(step_cfg, eval_context, gates)
        result = evaluate_requires(
            gates, eval_body, labels, preexisting_rule_ids=preexisting_ids
        )
        last_result = result
        merge_derived_allow_paths(context, gates)
        if record_findings:
            flaky_cases = collect_flaky_test_cases(gates)
            if flaky_cases:
                record_flaky_from_gates(flaky_cases, eval_context, step_id)
            emit_preexisting_failure_blocks(gates, eval_context)
            record_review_reverts(gates, step_id, issue_num)

        if result.gate_error is not None:
            return _on_gate_error(result)
        if record_findings and result.preexisting:
            record_preexisting_violations(
                result.preexisting, step_id, eval_context, issue_num
            )
        return None

    def phases():
        if req_ids:
            yield req_ids, body
        if has_accepts:
            yield step_cfg.accepts, fetch_fresh_issue_body(context)

    while True:
        gates_map.clear()
        blocking = []
        restart = False
        for phase_ids, phase_body in phases():
            exit_code = _evaluate_gate_ids(phase_ids, phase_body)
            if exit_code is not None:
                return exit_code
            assert last_result is not None
            blocking, tree_changed = _run_auto_fix_loop(
                list(last_result.blocking),
                inp=ContractInput(body=phase_body, labels=labels),
            )
            if tree_changed:
                restart = True
                break
            if blocking:
                break
        if not restart:
            break

    if not blocking:
        _write_pass(evaluated=True)
        return 0

    env_violation = next(
        (v for v in blocking if v.rule_id in ENVIRONMENT_RULE_IDS),
        None,
    )
    if env_violation is not None:
        rule_id = env_violation.rule_id
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="blocked",
            issue=issue_num,
            step=step_id,
            summary=(
                f"test environment failure in step {step_id}: "
                f"{rule_id}: {env_violation.message}"
            ),
            rule_id=rule_id,
            options=[f"resume_from_{step_id}"],
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="non_repairable",
                rule_ids=[rule_id],
            ),
        )
        raise_andon(get_forge(), full)
        return 1

    non_repairable = [
        v
        for v in blocking
        if not is_violation_repairable(
            v.rule_id,
            gates_map,
            step_id,
            gate_id=violation_source_gate(v, last_result, gates_map)
            if last_result is not None
            else None,
        )
    ]
    if non_repairable:
        options = build_andon_options(blocking, step_id)
        summary = (
            f"non-repairable gate violation in step {step_id}: "
            + "; ".join(v.message for v in non_repairable)
        )
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="non_repairable",
                rule_ids=[v.rule_id for v in blocking],
            ),
        )
        raise_andon(get_forge(), full)
        return 1

    cur_fps = frozenset(violation_fingerprint(v) for v in blocking)
    prev_no_progress = 0
    prev_fps: frozenset[tuple[str, str, str]] | None = None
    earlier_fps: tuple[frozenset[tuple[str, str, str]], ...] = ()
    repairs_done = 0
    initial_blocking = len(cur_fps)
    prev_findings = ""
    if prev_payload is not None:
        prev_no_progress = _payload_int(prev_payload, "no_progress")
        prev_set = _fingerprint_set(
            [
                item.get("fingerprint")
                for item in prev_payload.get("violations") or []
                if isinstance(item, dict)
            ]
        )
        if prev_set:
            prev_fps = prev_set
        raw_history = prev_payload.get("history")
        if isinstance(raw_history, list):
            earlier_fps = tuple(
                fps for fps in (_fingerprint_set(h) for h in raw_history) if fps
            )
        repairs_done = _payload_int(prev_payload, "repairs")
        initial_blocking = _payload_int(prev_payload, "initial_blocking") or len(
            cur_fps
        )
        prev_findings = str(prev_payload.get("previous_findings") or "")

    verdict = judge_progress(
        prev_fps,
        cur_fps,
        prev_no_progress,
        step_cfg.repair.max,
    )
    if verdict.outcome != "oscillation" and fingerprints_oscillate(
        cur_fps, earlier=earlier_fps, prev=prev_fps
    ):
        verdict = ProgressVerdict("oscillation", verdict.no_progress)
    if verdict.outcome == "continue" and (
        repairs_done >= step_cfg.repair.max + initial_blocking
    ):
        verdict = ProgressVerdict("limit", verdict.no_progress)

    if verdict.outcome == "oscillation":
        options = build_andon_options(blocking, step_id)
        summary = (
            f"repair oscillation detected in step {step_id}: "
            + "; ".join(sorted({v.rule_id for v in blocking}))
        )
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            rule_id="repair.oscillation",
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="repair_oscillation",
                rule_ids={v.rule_id for v in blocking},
            ),
        )
        _record(blocking)
        raise_andon(get_forge(), full)
        return 1

    if verdict.outcome == "limit":
        options = build_andon_options(blocking, step_id)
        summary = (
            f"requires evaluation failed after {verdict.no_progress} repair(s)"
            f" in step {step_id}: "
            + "; ".join(v.message for v in blocking)
        )
        full = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="repair_limit",
                rule_ids={v.rule_id for v in blocking},
                extra={
                    "repairs": repairs_done,
                    "no_progress": verdict.no_progress,
                },
            ),
        )
        _record(blocking)
        raise_andon(get_forge(), full)
        return 1

    violation_payload = [
        {
            "rule_id": v.rule_id,
            "message": v.message,
            "location": v.location or "",
            "fingerprint": fingerprint_triple(violation_fingerprint(v)),
        }
        for v in blocking
    ]
    from issuesmith.gates.review import previous_findings

    history = [*earlier_fps, *([prev_fps] if prev_fps is not None else [])]
    payload = {
        "step": step_id,
        "violations": violation_payload,
        "no_progress": verdict.no_progress,
        "lease": None,
        "repairs": repairs_done + 1,
        "initial_blocking": initial_blocking,
        "history": [
            [fingerprint_triple(fp) for fp in sorted(fps)] for fps in history
        ],
        "previous_findings": merge_findings(
            prev_findings, previous_findings(blocking, step_id)
        ),
    }
    if record_findings:
        record_requires_metrics(
            "requires_repair",
            step_id,
            issue_num,
            rule_ids=list(dict.fromkeys(v.rule_id for v in blocking)),
            violations=blocking,
        )
    _record(blocking)
    write_redo_section(sys.stdout, payload)
    reason = ", ".join(v.rule_id for v in blocking)
    write_reply_block(outcome="rejected", reason=reason)
    return 0
