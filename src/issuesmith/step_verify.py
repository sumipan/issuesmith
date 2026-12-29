"""Declarative step verify: design_doc checks via shared B1 gate bundle."""

from __future__ import annotations

import argparse
import contextvars
import json
import logging
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from ghdag.forge import ForgePort

from issuesmith.cli_errors import ContractParser
from issuesmith.config import get_config
from issuesmith.errors import InvalidValueError, read_user_text
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules import GATE_REGISTRY

logger = logging.getLogger(__name__)

_verify_issue_number: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_verify_issue_number", default=None
)

DESIGN_DOC_GATES = (
    "design_lint",
    "deps_format",
    "ac_format",
    "migration_plan",
    "milestone_consistency",
    "scope_breadth",
    "scope_coupling",
    "scope_size",
    "milestone_subdesign",
    "pin_bump",
    "change_table_scope",
    "allow_paths_forbidden",
)
_INTENTIONAL_HOLD_ID = "design_lint.intentional_hold"
_EXCLUDED_RULE_IDS = frozenset({_INTENTIONAL_HOLD_ID})
_REAL_LABEL_GATES = frozenset({"milestone_consistency"})


def assumed_labels(body: str, labels: list[str]) -> list[str]:
    """Return labels plus the milestone scope label when the body has a split plan but no label."""
    cfg = get_config()
    milestone = cfg.milestone_label
    if not milestone or milestone in labels:
        return list(labels)
    from issuesmith.gate_rules.milestone_consistency import MilestoneConsistencyRules

    mc = MilestoneConsistencyRules().check(body, labels)
    if any(v.rule_id == "milestone_consistency.label_missing" for v in mc):
        return [*labels, milestone]
    return list(labels)


def check_paths_must_not_exist_validity(body: str, labels: list[str] | None = None):
    """B1 helper: reject ``paths_must_not_exist`` this Issue cannot satisfy (#4257).

    Gate logic lives in ``gate_rules.scope_coupling``; this wrapper resolves the
    target clone and delegates so callers outside the gate registry can reuse it.
    """
    from issuesmith.context_hook import parse_issue_metadata
    from issuesmith.gate_rules.scope_coupling import check_paths_must_not_exist_contract
    from issuesmith.scope_gate import resolve_scope_root

    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        return []
    root = resolve_scope_root(metadata, get_config())
    if root is None:
        return []
    return check_paths_must_not_exist_contract(body, root)


def _normalize_metadata_allow_paths(metadata: dict) -> list[str]:
    raw = metadata.get("allow_paths", [])
    if isinstance(raw, str):
        return [p.lstrip("- ").strip() for p in raw.splitlines() if p.strip()]
    if isinstance(raw, list):
        return [str(p).lstrip("- ").strip() for p in raw if str(p).strip()]
    return []


def _host_gate_error_violation(gate_id: str, exc: BaseException) -> Violation:
    return Violation(
        rule_id="step_verify.host_gate_error",
        severity="fail",
        message=f"{gate_id}: {type(exc).__name__}: {exc}",
        location=None,
        auto_fixable=False,
        fix_hint=None,
    )


def _host_issue_gate_violations(
    body: str, labels: list[str], *, issue_number: int | None
) -> list[Violation]:
    from issuesmith.context_hook import parse_issue_metadata
    from issuesmith.gates import GateBuildContext, resolve_gate
    from issuesmith.scope_gate import resolve_scope_root

    cfg = get_config()
    gate_ids: list[str] = []
    for step in cfg.steps.values():
        for gate_id in step.requires:
            if ":" in gate_id and gate_id not in gate_ids:
                gate_ids.append(gate_id)
    if not gate_ids:
        return []

    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        return []

    root = resolve_scope_root(metadata, cfg)
    if root is None:
        return []

    base_branch = str(metadata.get("base_branch") or "main")
    allow_paths = _normalize_metadata_allow_paths(metadata)
    variables: dict[str, str] = {}
    if issue_number is not None:
        variables["issue_number"] = str(issue_number)

    build_ctx = GateBuildContext(
        worktree_path=root,
        allow_paths=allow_paths,
        base_branch=base_branch,
        variables=variables,
    )

    violations: list[Violation] = []
    for gate_id in gate_ids:
        try:
            entry = resolve_gate(gate_id)
        except Exception as exc:
            violations.append(_host_gate_error_violation(gate_id, exc))
            continue
        if entry.input_kind != "issue":
            continue
        try:
            gate = entry.build(build_ctx)
        except Exception as exc:
            violations.append(_host_gate_error_violation(gate_id, exc))
            continue
        try:
            violations.extend(gate.check(body, labels))
        except Exception as exc:
            violations.append(_host_gate_error_violation(gate_id, exc))
    return violations


def collect_violations(body: str, labels: list[str], *, issue_number: int | None = None):
    from issuesmith.gate_rules.deps_format import DepsFormatRules

    effective_issue = (
        issue_number
        if issue_number is not None
        else _verify_issue_number.get()
    )
    _assumed = assumed_labels(body, labels)
    violations = []
    for gate in DESIGN_DOC_GATES:
        gate_labels = labels if gate in _REAL_LABEL_GATES else _assumed
        if gate == "deps_format":
            violations.extend(
                DepsFormatRules(self_issue=effective_issue).check(body, gate_labels)
            )
        else:
            violations.extend(GATE_REGISTRY[gate]().check(body, gate_labels))
    violations.extend(
        _host_issue_gate_violations(body, labels, issue_number=effective_issue)
    )
    return [
        v
        for v in violations
        if v.rule_id not in _EXCLUDED_RULE_IDS
        and getattr(v, "severity", "fail") == "fail"
    ]


def _parse_prev_counts(report: str) -> Counter:
    """rule_id counts from a previous report's ``VERIFY_FAILED_CHECKS:`` line."""
    for line in report.splitlines():
        if line.startswith("VERIFY_FAILED_CHECKS:"):
            ids = line[len("VERIFY_FAILED_CHECKS:") :].split()
            return Counter(i for i in ids if i != "(none)")
    return Counter()


def detect_oscillation(violations, prev_report: str) -> Violation | None:
    """Fail when any rule_id has more violations than in ``prev_report`` (recovery made it worse)."""
    prev_counts = _parse_prev_counts(prev_report)
    curr_counts = Counter(v.rule_id for v in violations)
    oscillating = [rid for rid, cnt in curr_counts.items() if cnt > prev_counts.get(rid, 0)]
    if not oscillating:
        return None
    return Violation(
        rule_id="step_verify.oscillation_detected",
        severity="fail",
        message=(
            "Violation count increased after recovery (oscillation). "
            f"rule_id: {', '.join(oscillating)}"
        ),
        location=None,
        auto_fixable=False,
        fix_hint="Stop the recovery loop and fix the root cause (the gate logic) directly.",
    )


def _record_verify_check_metrics(
    step_id: str, issue_num: int, violations: list[Violation]
) -> None:
    try:
        from issuesmith.config import get_config
        from issuesmith.metrics_events import append_event, serialize_violations

        rule_ids = list(dict.fromkeys(v.rule_id for v in violations))
        append_event(
            get_config().paths.metrics,
            {
                "event": "verify_check",
                "step": step_id,
                "issue": issue_num,
                "rule_ids": rule_ids,
                "violations": serialize_violations(violations),
            },
        )
    except Exception as exc:
        logger.warning(
            "verify: could not write verify_check metrics for #%s step %s (%s: %s). "
            "Check that the metrics path is writable.",
            issue_num,
            step_id,
            type(exc).__name__,
            exc,
        )
        return


def effective_limits(body: str) -> dict[str, dict[str, int | bool]]:
    """Return scope_size and scope_gate limits effective for *body*."""
    from issuesmith.context_hook import parse_issue_metadata
    from issuesmith.scope_gate import override_from_metadata

    cfg = get_config()
    scope_size_cfg = cfg.scope_size
    limits: dict[str, dict[str, int | bool]] = {
        "scope_size": {
            "max_files": scope_size_cfg.max_files,
            "max_concerns": scope_size_cfg.max_concerns,
        },
    }
    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        metadata = {}
    base_gate = cfg.scope_gate
    gate_cfg = override_from_metadata(metadata, base_gate)
    if gate_cfg is None:
        gate_cfg = base_gate
    limits["scope_gate"] = {
        "enabled": gate_cfg.enabled,
        "max_files": gate_cfg.max_files,
        "max_lines": gate_cfg.max_lines,
        "hard_max_files": gate_cfg.hard_max_files,
    }
    return limits


def read_body_and_labels(
    body_file: str, labels_file: str | None
) -> tuple[str, list[str]]:
    """Read a body file and optional labels file; raise ``InvalidValueError``."""
    body = read_user_text(
        body_file,
        what="body file",
        missing_hint=(
            "check the path passed to --body-file; "
            "write the Issue body to that file first"
        ),
        error=InvalidValueError,
    )
    labels: list[str] = []
    if labels_file is not None:
        text = read_user_text(
            labels_file,
            what="labels file",
            missing_hint="check the path passed to --labels-file, or drop --labels-file",
            error=InvalidValueError,
        )
        labels = [line.strip() for line in text.splitlines() if line.strip()]
    return body, labels


def _validate_verify_cli_args(args: argparse.Namespace) -> int | None:
    from issuesmith.cli_errors import fail

    if args.body_file is None:
        if args.labels_file is not None:
            return fail(
                "INVALID_VALUE",
                "--labels-file requires --body-file",
                "add --body-file PATH, or drop --labels-file when verifying an Issue by number",
            )
        if args.json:
            return fail(
                "INVALID_VALUE",
                "--json requires --body-file",
                "add --body-file PATH, or drop --json when verifying an Issue by number",
            )
        if args.issue_number is None:
            return fail(
                "MISSING_ARGUMENT",
                "the following arguments are required: issue_number",
                "run 'issuesmith verify <step> ISSUE_NUMBER' or "
                "'issuesmith verify <step> --body-file PATH'",
            )
        return None
    if args.dry_run:
        return fail(
            "INVALID_VALUE",
            "--dry-run cannot be used with --body-file",
            "drop --dry-run; --body-file never writes to the Issue",
        )
    if not args.apply_deterministic:
        return fail(
            "INVALID_VALUE",
            "--no-apply-deterministic cannot be used with --body-file",
            "drop --no-apply-deterministic; it only applies when verifying an Issue by number",
        )
    return None


def _verify_from_body_file(step_id: str, args: argparse.Namespace) -> int:
    body, labels = read_body_and_labels(args.body_file, args.labels_file)

    violations = collect_violations(
        body,
        labels,
        issue_number=args.issue_number,
    )
    if args.prev_report is not None:
        if args.prev_report == "-":
            prev_report = sys.stdin.read()
        else:
            prev_report = read_user_text(
                args.prev_report, what="--prev-report file", error=InvalidValueError
            )
        oscillation = detect_oscillation(violations, prev_report)
        if oscillation is not None:
            violations.append(oscillation)

    limits = effective_limits(body)
    if args.json:
        payload = {
            "step": step_id,
            "issue": args.issue_number,
            "violations": [asdict(v) for v in violations],
            "limits": limits,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_report(violations))
    return 1 if violations else 0


def format_report(violations) -> str:
    if not violations:
        return "VERIFY_FAILED_CHECKS: (none)\n"
    lines = ["VERIFY_FAILED_CHECKS: " + " ".join(v.rule_id for v in violations), ""]
    for v in violations:
        lines.append(f"## {v.rule_id}")
        lines.append(v.message)
        if v.fix_hint:
            lines.append("FIX_HINT:")
            lines.append(v.fix_hint)
        lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class DeterministicRecoveryResult:
    """Result of :func:`apply_deterministic_recovery`."""

    body: str
    labels: list[str]
    applied: tuple[str, ...]
    remaining: tuple[Violation, ...]
    llm_violations: tuple[Violation, ...]
    can_done: bool
    unresolved_reason: str | None


def apply_deterministic_recovery(
    client: ForgePort,
    issue: int,
    body: str,
    labels: list[str],
    *,
    dry_run: bool = False,
    persist: bool = True,
) -> DeterministicRecoveryResult:
    """Apply auto-fixable helpers before LLM recovery."""
    from issuesmith.gate_rules.milestone_consistency import (
        apply_auto_fixable_helpers,
        apply_body_autofixes,
    )
    from issuesmith.gate_rules.milestone_subdesign_rules import (
        apply_inferred_dependency_fixes,
        apply_sub_plan_dep_format_fixes,
    )

    original_body = body
    new_labels = list(labels)
    applied: list[str] = []

    before = collect_violations(body, new_labels, issue_number=issue)
    before_ids = {v.rule_id for v in before}

    body, body_applied = apply_body_autofixes(body)
    body, dep_format_applied = apply_sub_plan_dep_format_fixes(body)
    body, dep_applied = apply_inferred_dependency_fixes(body)
    for fix_id in (*body_applied, *dep_format_applied, *dep_applied):
        if fix_id not in applied:
            applied.append(fix_id)

    mid = collect_violations(body, new_labels, issue_number=issue)
    body, new_labels, helper_applied = apply_auto_fixable_helpers(
        client, issue, body, new_labels, mid, dry_run=dry_run
    )
    for fix_id in helper_applied:
        if fix_id not in applied:
            applied.append(fix_id)

    if persist and not dry_run and body != original_body:
        client.issue_update(issue, body=body)

    remaining = collect_violations(body, new_labels, issue_number=issue)
    remaining_ids = {v.rule_id for v in remaining}
    can_done = not remaining
    unresolved_reason: str | None = None
    if not can_done:
        still = sorted(before_ids & remaining_ids)
        if still:
            unresolved_reason = (
                "same rule_id(s) remain after deterministic recovery: "
                + ", ".join(still)
            )
        else:
            unresolved_reason = (
                "verify still failing after deterministic recovery: "
                + ", ".join(sorted(remaining_ids))
            )
    llm_violations = tuple(v for v in remaining if not v.auto_fixable)
    return DeterministicRecoveryResult(
        body=body,
        labels=new_labels,
        applied=tuple(applied),
        remaining=tuple(remaining),
        llm_violations=llm_violations,
        can_done=can_done,
        unresolved_reason=unresolved_reason,
    )


def main(step_id: str, argv: list[str] | None = None) -> int:
    cfg = get_config()
    step = cfg.steps.get(step_id)
    if step is None or step.verify != "design_doc":
        print(f"verify: steps.{step_id}.verify is not declared", file=sys.stderr)
        return 2

    parser = ContractParser(command=f"verify {step_id}")
    parser.add_argument("issue_number", type=int, nargs="?")
    parser.add_argument("--body-file", default=None, metavar="PATH")
    parser.add_argument("--labels-file", default=None, metavar="PATH")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--prev-report", default=None, metavar="FILE")
    parser.add_argument(
        "--apply-deterministic",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not persist deterministic body/label/milestone changes",
    )
    args = parser.parse_args(list(argv or []))

    arg_error = _validate_verify_cli_args(args)
    if arg_error is not None:
        raise SystemExit(arg_error)
    try:
        return _verify_run(step_id, args)
    except InvalidValueError as exc:
        from issuesmith.cli_errors import fail

        return fail(exc.code, exc.message, exc.hint, output_json=args.json)


def _verify_run(step_id: str, args: argparse.Namespace) -> int:
    if args.body_file is not None:
        return _verify_from_body_file(step_id, args)

    from ghdag.forge import get_forge

    forge = get_forge()
    data = forge.issue_get(args.issue_number, fields=["body", "labels", "milestone"])
    body = data["body"] or ""
    labels = [label["name"] for label in data.get("labels", [])]
    issue_ctx = _verify_issue_number.set(args.issue_number)
    try:
        if args.apply_deterministic:
            result = apply_deterministic_recovery(
                forge,
                args.issue_number,
                body,
                labels,
                dry_run=args.dry_run,
                persist=not args.dry_run,
            )
            body = result.body
            labels = result.labels
            if result.applied:
                sys.stdout.write(
                    "DETERMINISTIC_APPLIED: " + " ".join(result.applied) + "\n"
                )
            if result.can_done:
                sys.stdout.write("VERIFY_RECOVERY: DONE\n")
            elif result.unresolved_reason:
                sys.stdout.write("VERIFY_RECOVERY: UNRESOLVED\n")
                sys.stdout.write(f"REASON: {result.unresolved_reason}\n")
            violations = list(result.remaining)
        else:
            violations = collect_violations(
                body,
                labels,
                issue_number=args.issue_number,
            )

        if args.prev_report is not None:
            if args.prev_report == "-":
                prev_report = sys.stdin.read()
            else:
                prev_report = read_user_text(
                    args.prev_report,
                    what="--prev-report file",
                    error=InvalidValueError,
                )
            oscillation = detect_oscillation(violations, prev_report)
            if oscillation is not None:
                violations.append(oscillation)
        if not args.dry_run:
            _record_verify_check_metrics(step_id, args.issue_number, violations)
        sys.stdout.write(format_report(violations))
        return 1 if violations else 0
    finally:
        _verify_issue_number.reset(issue_ctx)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
