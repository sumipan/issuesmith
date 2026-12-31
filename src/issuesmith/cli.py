"""Unified issuesmith CLI (``python3 -m issuesmith <subcommand>``)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from ghdag import GhdagError

from issuesmith import env as env_vars
from issuesmith.cli_errors import ERROR_EXIT, ContractParser, fail, unknown_command_hint
from issuesmith.errors import IssuesmithError

_READ_ONLY_COMMANDS = frozenset(
    {"deps", "tier", "gate-preflight", "doctor", "metrics", "comments"}
)
_READ_ONLY_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "andon": frozenset({"list"}),
    "queue": frozenset({"status"}),
    "config": frozenset({"show", "schema"}),
    "milestone": frozenset({"status"}),
    "preexisting-failures": frozenset({"list"}),
}
_READ_ONLY_GH = frozenset(
    {
        ("issue", "view"),
        ("issue", "list"),
        ("pr", "view"),
        ("pr", "diff"),
        ("pr", "list"),
        ("pr", "checks"),
    }
)
_READ_ONLY_HELP_COMMANDS = frozenset(
    {"deps", "andon", "labels", "doctor", "milestone", "config", "lanes", "preexisting-failures"}
)

_USAGE = """\
usage: issuesmith <command> ...

commands:
  context
  gate-preflight (--gate G | --step S) --body-file F [--labels-file F] [--json]
  verify <step> <issue> | verify <step> [<issue>] --body-file <file> [--labels-file <file>] [--json]
  deps check <issue> [--json]
  queue  tier  comments  gh
  engine  dispatch  publish  labels  doctor  version-bump
  resume --from <step> | --phase <phase> | --rebuild
  convert-to-milestone
  milestone  status / resume / consolidate <child> --into <sibling>
  config show [--json] | schema [<name>]
  observe [--apply] [--json]
  lanes check [--apply] [--json] [--out PATH]
  metrics rework [--since YYYY-MM-DD] [--issue N] [--audit PATH] [--json]
  metrics leadtime [--since YYYY-MM-DD] [--issue N] [--json]
  preexisting-failures list [--json]
  tick --all  (one pass of the periodic commands over every line)
  main-health [--rerun] [--json]  (run observe.main_health.command on the base branch, write state)
  mcp  (stdio MCP server)
  andon list | answer <id> <action> [--by human|agent] | auto-answer | diagnose
    (--by is required unless stdin is a terminal outside a DAG job)
  rehearse check-steps [--config PATH] [--json]
"""

def _parse_args(parser: ContractParser, argv: list[str]) -> argparse.Namespace | int:
    """Parse argv; on argparse failure return an exit code instead of raising."""
    try:
        return parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return 0 if code is None else int(code)


def _run_context(argv: list[str]) -> int:
    sys.argv = ["issuesmith.context_hook", *argv]
    from issuesmith.context_hook import main as hook_main

    hook_main()
    return 0


def _preflight_normalize_allow_paths(metadata: dict) -> list[str]:
    raw = metadata.get("allow_paths", [])
    if isinstance(raw, str):
        return [p.lstrip("- ").strip() for p in raw.splitlines() if p.strip()]
    if isinstance(raw, list):
        return [str(p).lstrip("- ").strip() for p in raw if str(p).strip()]
    return []


def _preflight_host_gate_error(gate_id: str, exc: BaseException):
    from issuesmith.gate_registry import Violation

    return Violation(
        rule_id="step_verify.host_gate_error",
        severity="fail",
        message=f"{gate_id}: {type(exc).__name__}: {exc}",
        location=None,
        auto_fixable=False,
        fix_hint=None,
    )


def _preflight_step(step_id: str, body: str, labels: list[str]) -> dict[str, Any]:
    """Run ``steps.<step_id>.requires`` issue gates against *body*; see gate_rules README."""
    from issuesmith.config import get_config
    from issuesmith.context_hook import parse_issue_metadata
    from issuesmith.gates import GateBuildContext, resolve_gate
    from issuesmith.scope_gate import resolve_scope_root

    cfg = get_config()
    step = cfg.steps[step_id]

    try:
        metadata = parse_issue_metadata(body)
        root = resolve_scope_root(metadata, cfg)
        base_branch = str(metadata.get("base_branch") or "main")
        allow_paths = _preflight_normalize_allow_paths(metadata)
    except Exception:
        root = None
        allow_paths = []
        base_branch = "main"

    build_ctx = GateBuildContext(
        worktree_path=root,
        allow_paths=allow_paths,
        base_branch=base_branch,
        step_id=step_id,
        variables={},
    )

    violations: list[dict[str, Any]] = []
    skipped: list[str] = []
    for gate_id in step.requires:
        try:
            entry = resolve_gate(gate_id)
        except Exception as exc:
            v = _preflight_host_gate_error(gate_id, exc)
            violations.append({**asdict(v), "gate": gate_id})
            continue
        if entry.input_kind != "issue" or gate_id == "deps":
            skipped.append(gate_id)
            continue
        try:
            gate = entry.build(build_ctx)
        except Exception as exc:
            v = _preflight_host_gate_error(gate_id, exc)
            violations.append({**asdict(v), "gate": gate_id})
            continue
        try:
            for v in gate.check(body, labels):
                violations.append({**asdict(v), "gate": gate_id})
        except Exception as exc:
            v = _preflight_host_gate_error(gate_id, exc)
            violations.append({**asdict(v), "gate": gate_id})

    return {"step": step_id, "violations": violations, "skipped": skipped}


def _preflight_violations_exit_code(violations: list[dict[str, Any]]) -> int:
    if any(v.get("severity") == "fail" for v in violations):
        return 1
    return 0


def _run_gate_preflight(argv: list[str]) -> int:

    import issuesmith.gate_rules  # noqa: F401 — populates GATE_REGISTRY
    from issuesmith.config import get_config
    from issuesmith.gate_registry import GATE_REGISTRY

    parser = ContractParser(command="gate-preflight", json_errors=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--gate", help="Gate name (rule-class GATE_REGISTRY)")
    mode.add_argument("--step", help="Step id (runs steps.<id>.requires issue gates)")
    parser.add_argument("--json", action="store_true", help="Print errors as JSON")
    parser.add_argument("--body-file", required=True, help="Path to issue body text file")
    parser.add_argument("--labels-file", default=None, help="Path to newline-separated labels file")
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed

    from issuesmith import step_verify

    body, labels = step_verify.read_body_and_labels(args.body_file, args.labels_file)

    if args.step is not None:
        if args.step not in get_config().steps:
            configured = ", ".join(sorted(get_config().steps))
            return fail(
                "INVALID_VALUE",
                f"step {args.step!r} is not configured",
                f"configured steps: {configured}",
                output_json=args.json,
            )
        payload = _preflight_step(args.step, body, labels)
        print(json.dumps(payload))
        return _preflight_violations_exit_code(payload["violations"])

    if args.gate not in GATE_REGISTRY:
        registered = ", ".join(sorted(GATE_REGISTRY))
        return fail(
            "INVALID_VALUE",
            f"gate {args.gate!r} is not registered",
            f"registered gates: {registered}",
            output_json=args.json,
        )

    rule_cls = GATE_REGISTRY[args.gate]
    violations = rule_cls().check(body, labels)
    violation_dicts = [asdict(v) for v in violations]
    print(json.dumps(violation_dicts))
    return _preflight_violations_exit_code(violation_dicts)


def _cmd_verify(argv: list[str]) -> int:
    if not argv:
        return fail("MISSING_ARGUMENT", "verify: step id required", "pass a step id, e.g. p1")
    step_id, *rest = argv
    from issuesmith.config import get_config

    step = get_config().steps.get(step_id)
    if step is not None and step.verify == "design_doc":
        from issuesmith.step_verify import main as step_verify_main

        return int(step_verify_main(step_id, rest))

    return fail(
        "NOT_FOUND",
        f"verify: steps.{step_id}.verify is not declared",
        f"declare steps.{step_id}.verify in issuesmith.yaml",
    )


def _cmd_queue(argv: list[str]) -> int:
    from issuesmith.queue import main as queue_main

    return int(queue_main(argv))


def _deps_parser() -> ContractParser:
    parser = ContractParser(command="deps", json_errors=True)
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check")
    check.add_argument("issue", type=int)
    check.add_argument("--json", action="store_true")
    return parser


def deps_check_payload(issue: int) -> dict[str, Any]:
    from issuesmith.dep_extractor import check_issue, check_result_to_dict

    return check_result_to_dict(check_issue(issue))


def _cmd_deps(argv: list[str]) -> int:
    parser = _deps_parser()
    if not argv:
        return fail("MISSING_ARGUMENT", "subcommand required", "subcommands: check")
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.cmd == "check":
        print(json.dumps(deps_check_payload(args.issue)))
        return 0
    return fail("UNKNOWN_COMMAND", f"unknown deps subcommand: {args.cmd}",
        output_json=getattr(args, "json", False),
    )


def _cmd_tier(argv: list[str]) -> int:
    if not argv:
        return fail("MISSING_ARGUMENT", "tier: step id required", "pass a step id, e.g. p1")
    step_id, *rest = argv
    from issuesmith.config import get_config

    step = get_config().steps.get(step_id)
    if step is not None and step.tier is not None:
        from issuesmith.step_tier import main as step_tier_main

        return int(step_tier_main(step_id, rest))

    return fail(
        "NOT_FOUND",
        f"tier: steps.{step_id}.tier is not declared",
        f"declare steps.{step_id}.tier in issuesmith.yaml",
    )


def _cmd_comments(argv: list[str]) -> int:
    sys.argv = ["issuesmith.pipeline_comments", *argv]
    from issuesmith.pipeline_comments import main as comments_main

    return int(comments_main())


def _cmd_gh(argv: list[str]) -> int:
    sys.argv = ["issuesmith.github_api", *argv]
    from issuesmith.github_api import main as gh_main

    gh_main()
    return 0


def _cmd_engine(argv: list[str]) -> int:
    from issuesmith.engine import main as engine_main

    return int(engine_main(argv))


def _cmd_dispatch(argv: list[str]) -> int:
    from issuesmith.ops.dispatch import main as dispatch_main

    with env_vars.scoped({env_vars.CALLER_STEP: argv[0]} if argv else {}):
        return int(dispatch_main(argv))


def _cmd_publish(argv: list[str]) -> int:
    from issuesmith.ops.publish import main as publish_main

    return int(publish_main(argv))


def _andon_parser() -> ContractParser:
    parser = ContractParser(command="andon")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--all", action="store_true")
    p_list.add_argument("--json", action="store_true")
    p_answer = sub.add_parser(
        "answer",
        help="answer an andon; --by is required unless stdin is a terminal outside a DAG job",
    )
    p_answer.add_argument("andon_id")
    p_answer.add_argument("action")
    p_answer.add_argument(
        "--by",
        default=None,
        choices=["human", "agent"],
        help=(
            "who answers; required unless stdin is a terminal outside a DAG job "
            "(then it defaults to human)"
        ),
    )
    p_answer.add_argument("--via", default="cli")
    p_answer.add_argument("--via-job", default="")
    p_auto = sub.add_parser("auto-answer")
    p_auto.add_argument("--apply", action="store_true")
    p_auto.add_argument("--json", action="store_true")
    p_diag = sub.add_parser("diagnose")
    p_diag.add_argument("--apply", action="store_true")
    p_diag.add_argument("--json", action="store_true")
    return parser


def andon_list_payload() -> list[dict[str, Any]]:
    from ghdag.forge import get_forge

    from issuesmith.andon import list_open_records

    records = list_open_records(get_forge()) + _issueless_andon_records()
    return sorted(records, key=lambda r: _andon_sort_key(r["kind"], r["step"]))


def _stored_issueless_andons() -> list[dict[str, str]]:
    import logging

    from issuesmith.queue_store import QueueStateBrokenError, QueueStore

    # A ConfigError for queue paths inside the package must propagate.
    try:
        return QueueStore().observe_open_andons()
    except (OSError, QueueStateBrokenError):
        logging.getLogger(__name__).warning(
            "andon: cannot read observe andons from the queue state", exc_info=True
        )
        return []


def _issueless_andon_records() -> list[dict[str, Any]]:
    """Open andons that belong to no Issue, shaped like ``list_open_records`` entries."""
    from issuesmith.andon import AndonRecord

    return [
        {
            **asdict(
                AndonRecord(
                    id=e["id"],
                    kind=str(e.get("kind", "")),
                    issue=0,
                    step="observe",
                    summary=str(e.get("summary", "")),
                    evidence=str(e.get("evidence", "")),
                )
            ),
            "cause": "unknown",
            "fix_kinds": [],
            "prior_reruns": 0,
            "repeated": False,
            "actions": [],
            "raised_at": e.get("raised_at", ""),
            "notes": {},
        }
        for e in _stored_issueless_andons()
    ]


def _andon_sort_key(kind: str, step: str) -> int:
    if kind == "decision":
        return 0
    if kind == "broken":
        return 1
    if kind == "blocked" and step != "observe":
        return 2
    return 3


def _active_issue_numbers(cfg: Any) -> set[int]:
    """Issue numbers that must not receive andon auto-answer (queue + in-flight + live DAG)."""
    from issuesmith.observe.dag_state import load_dag_states
    from issuesmith.queue_store import QueueStore

    active: set[int] = set()
    try:
        snap = QueueStore().snapshot()
        for req in snap.active_requests:
            active.add(req.issue)
        for entry in snap.in_flight:
            raw_issue = entry.get("issue")
            if isinstance(raw_issue, int) and not isinstance(raw_issue, bool) and raw_issue > 0:
                active.add(raw_issue)
    except OSError:
        pass

    try:
        dag_states = load_dag_states(
            cfg.paths.exec_jsonl,
            cfg.paths.done_dir,
            cfg.paths.done_dir.parent / "running",
        )
    except OSError:
        dag_states = {}
    for issue, dag in dag_states.items():
        if dag.status in ("running", "pending"):
            active.add(issue)
    return active


def andon_diagnose_payload(*, apply: bool = False) -> dict[str, Any]:
    """Plan (and with ``apply`` run) andon diagnoses; return what ``andon diagnose --json`` prints."""
    from datetime import datetime, timezone

    from ghdag.forge import get_forge

    from issuesmith.andon import list_open_records
    from issuesmith.config import get_config
    from issuesmith.diagnose import (
        DiagnosePlan,
        apply_diagnose_plan,
        diagnoses_ledger_path,
        plan_diagnoses,
    )

    client = get_forge()
    cfg = get_config()
    settings = cfg.andon.diagnose
    if not settings.enabled:
        diagnose_plan = DiagnosePlan()
    else:
        records = list_open_records(client)
        diagnose_plan = plan_diagnoses(
            client,
            records,
            now=datetime.now(timezone.utc),
            active_issues=_active_issue_numbers(cfg),
            settings=settings,
            ledger_path=diagnoses_ledger_path(cfg.root),
        )
        if apply:
            diagnose_plan = apply_diagnose_plan(
                client,
                diagnose_plan,
                exec_jsonl=cfg.paths.exec_jsonl,
            )
    return {
        "bundled": diagnose_plan.bundled,
        "requested": diagnose_plan.requested,
        "failures": diagnose_plan.failures,
    }


def andon_answer_payload(
    andon_id: str,
    action: str,
    *,
    by: str = "human",
    via: str = "cli",
    via_job: str = "",
) -> dict[str, Any]:
    """Answer an andon; return ``{"andon_id", "action"}`` or raise :class:`IssuesmithError`."""
    from ghdag.forge import get_forge

    from issuesmith.andon import answer

    if any(e["id"] == andon_id for e in _stored_issueless_andons()):
        raise IssuesmithError(
            f"andon {andon_id} belongs to no Issue and cannot be answered",
            code="INVALID_VALUE",
            hint="it closes by itself when its condition clears; see issuesmith queue status",
        )
    client = get_forge()
    import logging

    widen_step: str | None = None
    if action.startswith("widen:"):
        try:
            from issuesmith.andon import list_open, widen_resume_step

            rec = next((a for a in list_open(client) if a.id == andon_id), None)
            widen_step = widen_resume_step(rec) if rec is not None else None
        except Exception:  # noqa: BLE001 — only used to pick the hint's step
            logging.getLogger(__name__).debug("widen hint step not resolved", exc_info=True)
    try:
        resume_failure = answer(
            client,
            andon_id,
            action,
            answered_by=by,
            via=via,
            via_job=via_job,
        )
    except IssuesmithError:
        raise
    except ValueError as exc:
        raise IssuesmithError(str(exc), code="INVALID_VALUE") from exc
    if resume_failure is not None:
        from issuesmith.config import get_config
        from issuesmith.queue import handler_for_failed_step

        parts = andon_id.split(":")
        issue_s = parts[1] if len(parts) > 1 else "?"
        if action == "redesign":
            cfg = get_config()
            design = cfg.design_phase()
            if design is None:
                hint = "redesign needs a phases[] entry with role: design"
            else:
                hint = (
                    f"clear the {design.name} and later phase labels, then run "
                    f"python3 -m ghdag trigger {issue_s} --handler {design.handler} "
                    f"--workflow {cfg.workflow_name()} --redispatch --reason redesign"
                )
            raise IssuesmithError(
                f"answered {andon_id} but redesign failed: {resume_failure}",
                code="FAILED",
                hint=hint,
            )
        if action.startswith("widen:"):
            from_step = widen_step or (parts[2] if len(parts) > 2 else "?")
            raise IssuesmithError(
                f"answered {andon_id} but widen failed: {resume_failure}",
                code="FAILED",
                hint=(
                    "edit allow_paths in the Issue body, then "
                    f"issuesmith resume {issue_s} --from {from_step} --workflow "
                    f"{get_config().workflow_name()} --handler {handler_for_failed_step(from_step)}"
                ),
            )
        if action == "design_changed":
            raise IssuesmithError(
                f"answered {andon_id} but rebuild failed: {resume_failure}",
                code="FAILED",
                hint=f"issuesmith resume {issue_s} --rebuild to retry",
            )
        if action.startswith("resume_from_"):
            from_step = action[len("resume_from_") :]
        elif action == "resume" and len(parts) > 2:
            from_step = parts[2]
        else:
            from_step = parts[2] if len(parts) > 2 else "?"
        workflow = get_config().workflow_name()
        handler = handler_for_failed_step(from_step)
        raise IssuesmithError(
            f"answered {andon_id} but resume failed: {resume_failure}",
            code="FAILED",
            hint=(
                f"issuesmith resume {issue_s} --from {from_step} --workflow {workflow} "
                f"--handler {handler} to resume manually"
            ),
        )
    return {"andon_id": andon_id, "action": action}


def _stdin_is_terminal() -> bool:
    stream = sys.stdin
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (ValueError, OSError):
        return False


def _cmd_andon(argv: list[str]) -> int:
    from issuesmith.andon import (
        apply_auto_answers,
        list_open,
        list_open_records,
        plan_auto_answers,
    )

    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            "subcommands: list, answer, auto-answer, diagnose",
        )
    parser = _andon_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.subcmd == "answer" and args.by is None:
        if _stdin_is_terminal() and not env_vars.task_uuid():
            args.by = "human"
        else:
            return fail(
                "MISSING_ARGUMENT",
                "andon answer: --by is required when stdin is not a terminal or inside a DAG job",
                "add --by agent if an agent or a script is answering, "
                "or --by human if you are typing it on behalf of a person",
            )
    from ghdag.forge import get_forge

    client = get_forge()

    if args.subcmd == "list":
        if args.json:
            if args.all:
                records = list_open_records(client) + _issueless_andon_records()
            else:
                records = andon_list_payload()
            print(json.dumps(records, ensure_ascii=False))
            return 0
        andons = list_open(client)
        if not args.all:
            andons = sorted(andons, key=lambda a: _andon_sort_key(a.kind, a.step))
        issueless = _issueless_andon_records()
        if not andons and not issueless:
            print("no open andons")
        for a in andons:
            print(f"{a.id}\t{a.kind}\tissue #{a.issue}\t{a.summary}")
        for r in issueless:
            print(f"{r['id']}\t{r['kind']}\tno issue\t{r['summary']}")
        return 0

    if args.subcmd == "diagnose":
        diagnose_result = andon_diagnose_payload(apply=args.apply)
        if args.json:
            print(json.dumps(diagnose_result, ensure_ascii=False))
            return 0
        for entry in diagnose_result["bundled"]:
            print(
                f"bundle {entry.get('andon_id')} issue #{entry.get('issue')} "
                f"with {entry.get('bundled_with')}"
            )
        for entry in diagnose_result["requested"]:
            print(
                f"request {entry.get('andon_id')} issue #{entry.get('issue')} "
                f"handler={entry.get('handler')}"
            )
        for entry in diagnose_result["failures"]:
            print(
                f"failure {entry.get('andon_id')} {entry.get('operation')}: "
                f"{entry.get('error')}"
            )
        return 0

    if args.subcmd == "auto-answer":
        from issuesmith.config import get_config

        cfg = get_config()
        rules = cfg.andon.auto_answer
        answer_plan = plan_auto_answers(
            client,
            rules,
            active_issues=_active_issue_numbers(cfg),
        )
        if args.apply:
            apply_auto_answers(client, answer_plan)
        if args.json:
            print(json.dumps(answer_plan.__dict__, ensure_ascii=False))
            return 0
        for entry in answer_plan.answers:
            print(
                f"answer {entry['andon_id']} issue #{entry['issue']} "
                f"rule={entry['rule']} action={entry['action']}"
            )
        for entry in answer_plan.escalations:
            print(f"escalation {entry.get('kind')} issue #{entry.get('issue', '-')}")
        return 0

    if args.subcmd == "answer":
        try:
            andon_answer_payload(
                args.andon_id,
                args.action,
                by=args.by,
                via=args.via,
                via_job=args.via_job,
            )
        except IssuesmithError as exc:
            return fail(exc.code, exc.message, exc.hint)
        print(f"answered {args.andon_id} with: {args.action}")
        return 0

    return fail("UNKNOWN_COMMAND", f"unknown andon subcommand: {args.subcmd}")


def _labels_parser() -> ContractParser:
    parser = ContractParser(command="labels")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p = sub.add_parser("reconcile")
    p.add_argument("--fix", action="store_true")
    p.add_argument("--json", action="store_true")
    sub.add_parser("reset").add_argument("issue", type=int)
    return parser


def labels_reconcile_payload(*, fix: bool = False) -> list[dict[str, Any]]:
    """Return the divergences ``labels reconcile --json`` prints; ``fix`` also repairs them."""
    from ghdag.forge import get_forge

    from issuesmith.ops.labels import reconcile

    return reconcile(get_forge(), fix=fix, emit=False)


def _cmd_labels(argv: list[str]) -> int:
    if not argv:
        return fail("MISSING_ARGUMENT", "subcommand required", "subcommands: reconcile, reset")
    parser = _labels_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    from ghdag.forge import get_forge

    if args.subcmd == "reconcile":
        from issuesmith.ops.labels import format_divergence

        divergences = labels_reconcile_payload(fix=args.fix)
        if args.json:
            print(json.dumps(divergences, ensure_ascii=False))
        else:
            for div in divergences:
                print(format_divergence(div))
        return 0
    if args.subcmd == "reset":
        from issuesmith.ops.labels import reset_issue

        _add, remove = reset_issue(get_forge(), args.issue)
        if remove:
            print(" ".join(remove))
        return 0
    return fail("UNKNOWN_COMMAND", f"unknown labels subcommand: {args.subcmd}")


def _doctor_parser() -> ContractParser:
    parser = ContractParser(command="doctor")
    parser.add_argument("--json", action="store_true")
    return parser


def _cmd_doctor(argv: list[str]) -> int:
    from issuesmith.ops.preflight import main as preflight_main

    parser = _doctor_parser()
    if argv and argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    return int(preflight_main(as_json=args.json))


def _cmd_version_bump(argv: list[str]) -> int:
    from issuesmith.ops.version_bump import main as bump_main

    return int(bump_main(argv))


def _cmd_resume(argv: list[str]) -> int:
    parser = ContractParser(command="resume")
    parser.add_argument("issue", type=int)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--from", dest="from_step")
    group.add_argument("--phase")
    group.add_argument(
        "--rebuild",
        action="store_true",
        help="delete the worktree and its branch (local and remote), then resume from the prepare step",
    )
    parser.add_argument(
        "--workflow",
        default=None,
        help="ghdag workflow name for --from (default: name in the workflow YAML at paths.workflow)",
    )
    parser.add_argument(
        "--handler",
        default=None,
        help="ghdag handler name for --from (default: derived from the step)",
    )
    parser.add_argument(
        "--mark-done",
        dest="mark_done",
        action="append",
        default=None,
        help="mark a failed/cancelled/skipped ancestor step as succeeded before recovering"
        " (requires --from; may be repeated)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --from: re-run the step and everything downstream even if they already succeeded",
    )
    args = parser.parse_args(argv)
    if args.rebuild:
        for flag, value in (
            ("--workflow", args.workflow),
            ("--handler", args.handler),
            ("--mark-done", args.mark_done),
            ("--force", args.force),
        ):
            if value:
                parser.error(f"argument --rebuild: not allowed with argument {flag}")
        rebuild = True
    else:
        rebuild = False
    if args.mark_done and args.from_step is None:
        parser.error("--mark-done requires --from")
    from issuesmith.resume import resume_payload

    try:
        payload = resume_payload(
            args.issue,
            from_step=args.from_step,
            phase=args.phase,
            workflow=args.workflow,
            handler=args.handler,
            mark_done=args.mark_done,
            force=bool(args.force),
            rebuild=rebuild,
        )
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    sys.stdout.write(payload["stdout"])
    return int(payload["rc"])


def _cmd_convert_to_milestone(argv: list[str]) -> int:
    from issuesmith.convert_to_milestone import main as convert_main

    return int(convert_main(argv))


def _milestone_parser() -> ContractParser:
    parser = ContractParser(command="milestone")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_status = sub.add_parser("status")
    p_status.add_argument("parent", type=int)
    p_status.add_argument("--json", action="store_true")
    p_resume = sub.add_parser("resume")
    p_resume.add_argument("parent", type=int)
    p_cons = sub.add_parser("consolidate")
    p_cons.add_argument("child", type=int)
    p_cons.add_argument("--into", type=int, required=True, dest="into_sibling")
    return parser


def _cmd_milestone(argv: list[str]) -> int:
    from issuesmith.milestone import (
        milestone_consolidate,
        milestone_resume_payload,
        milestone_status,
        milestone_status_payload,
    )

    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            "subcommands: status, resume, consolidate",
        )
    parser = _milestone_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.cmd == "status":
        if args.json:
            try:
                payload = milestone_status_payload(args.parent)
            except IssuesmithError as exc:
                return fail(exc.code, exc.message, exc.hint, output_json=True)
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        return milestone_status(args.parent)
    if args.cmd == "resume":
        try:
            milestone_resume_payload(args.parent)
        except IssuesmithError as exc:
            return fail(exc.code, exc.message, exc.hint)
        print(f"milestone chain #{args.parent}: resumed")
        return 0
    if args.cmd == "consolidate":
        return milestone_consolidate(args.child, args.into_sibling)
    return fail("UNKNOWN_COMMAND", f"unknown milestone subcommand: {args.cmd}")


_NOT_FOUND_HINT = (
    "check the Issue number, and that `repo` in issuesmith.yaml names the "
    "repository that holds it"
)


def _json_default(o: object) -> object:
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    return str(o)


def _config_subcommand_hint() -> str:
    return "subcommands: show, schema [<name>], extract-line"


def _config_parser() -> ContractParser:
    parser = ContractParser(command="config", json_errors=True)
    sub = parser.add_subparsers(dest="subcmd", required=True)
    show = sub.add_parser("show")
    show.add_argument("--json", action="store_true")
    schema = sub.add_parser("schema")
    schema.add_argument("name", nargs="?", default=None)
    extract = sub.add_parser("extract-line")
    extract.add_argument("line_name")
    extract.add_argument("dest_dir")
    return parser


def config_show_payload() -> dict[str, Any]:
    """Return the effective config as the JSON ``config show`` prints."""
    from issuesmith.config import get_config
    from issuesmith.gates import validate_step_requires

    cfg = get_config()
    validate_step_requires(cfg.steps)
    return json.loads(json.dumps(asdict(cfg), default=_json_default))


def config_schema_payload(name: str | None = None) -> dict[str, Any]:
    """Return the JSON schema ``config schema [name]`` prints (default ``issuesmith-config``)."""
    from issuesmith.schemas import load_schema

    return load_schema(name or "issuesmith-config")


def _cmd_config(argv: list[str]) -> int:
    if not argv:
        return fail("MISSING_ARGUMENT", "subcommand required", _config_subcommand_hint())
    parser = _config_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.subcmd == "schema":
        try:
            schema = config_schema_payload(args.name)
        except IssuesmithError as exc:
            return fail(exc.code, exc.message, exc.hint)
        print(json.dumps(schema, indent=2))
        return 0
    if args.subcmd == "extract-line":
        from issuesmith.lines import LINES, extract_line

        if args.line_name not in LINES:
            return fail(
                "INVALID_VALUE",
                f"unknown line: {args.line_name}",
                f"lines: {', '.join(LINES)}",
            )
        dest = Path(args.dest_dir)
        try:
            written = extract_line(args.line_name, dest)
        except FileExistsError as exc:
            return fail("CONFLICT", str(exc))
        for path in sorted(written, key=lambda p: str(p.relative_to(dest))):
            print(path.relative_to(dest))
        return 0
    if args.subcmd != "show":
        return fail("UNKNOWN_COMMAND", f"unknown config subcommand: {args.subcmd}",
            output_json=getattr(args, "json", False),
        )
    print(json.dumps(config_show_payload(), indent=2))
    return 0


def _cmd_observe(argv: list[str]) -> int:
    import json as _json

    parser = ContractParser(command="observe")
    parser.add_argument("--apply", action="store_true", help="Execute policy actions")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON output")
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed

    from ghdag.forge import get_forge

    from issuesmith.config import get_config
    from issuesmith.observe import observe
    from issuesmith.queue_store import QueueStore

    cfg = get_config()
    store = QueueStore()
    snapshot = store.snapshot()
    client = get_forge()

    events = observe(snapshot, client, cfg)

    if args.as_json:
        import dataclasses
        print(_json.dumps([dataclasses.asdict(e) for e in events], ensure_ascii=False, default=_json_default))
    else:
        for evt in events:
            print(f"  {evt.kind}: {evt}")

    if args.apply:
        from issuesmith.observe.policy import evaluate, execute
        actions = evaluate(events, cfg.observe)
        execute(actions, store, sinks=[], client=client)
        if not args.as_json:
            print(f"applied {len(actions)} action(s)")

    return 0


def _cmd_metrics_rework(argv: list[str]) -> int:
    from issuesmith.metrics_rework import main as metrics_rework_main

    return int(metrics_rework_main(argv))


def _cmd_metrics_leadtime(argv: list[str]) -> int:
    from issuesmith.metrics_leadtime import main as metrics_leadtime_main

    return int(metrics_leadtime_main(argv))


def _cmd_metrics(argv: list[str]) -> int:
    if not argv:
        return fail(
            "UNKNOWN_COMMAND",
            "metrics: missing subcommand",
            "usage: issuesmith metrics rework | leadtime ...",
        )
    if argv[0] == "rework":
        return _cmd_metrics_rework(argv[1:])
    if argv[0] == "leadtime":
        return _cmd_metrics_leadtime(argv[1:])
    return fail(
        "UNKNOWN_COMMAND",
        f"metrics: unknown subcommand {argv[0]!r}",
        "usage: issuesmith metrics rework | leadtime ...",
    )


def _cmd_tick(argv: list[str]) -> int:
    parser = ContractParser(command="tick")
    parser.add_argument("--all", action="store_true", dest="all_lines")
    args = _parse_args(parser, argv)
    if isinstance(args, int):
        return args
    if not args.all_lines:
        return fail("MISSING_ARGUMENT", "tick requires --all", "run: issuesmith tick --all")
    from issuesmith.ops.tick import run_pass

    return run_pass()


def _cmd_main_health(argv: list[str]) -> int:
    parser = ContractParser(command="main-health", json_errors=True)
    parser.add_argument("--rerun", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = _parse_args(parser, argv)
    if isinstance(args, int):
        return args
    from issuesmith.config import get_config
    from issuesmith.observe.main_health import (
        MainHealthError,
        check,
        state_path,
    )

    cfg = get_config()
    mh = cfg.observe.main_health
    if mh is None:
        if args.json:
            print(json.dumps({"status": "disabled"}))
        else:
            print("main_health: disabled")
        return 0
    had_worktree = mh.worktree.is_dir()
    try:
        state = check(mh, state_path(cfg), repo_root=cfg.root, rerun=args.rerun)
    except MainHealthError as exc:
        return fail("FAILED", str(exc), output_json=args.json)
    if args.json:
        print(
            json.dumps(
                {
                    "status": state.status,
                    "sha": state.sha,
                    "reason": state.reason,
                    "failing": list(state.failing),
                    "checked_at": state.checked_at,
                    "output_tail": state.output_tail,
                    "created_worktree": (
                        str(mh.worktree)
                        if not had_worktree and mh.worktree.is_dir()
                        else None
                    ),
                }
            )
        )
        return 0
    if not had_worktree and mh.worktree.is_dir():
        print(f"main_health: created worktree {mh.worktree}")
    print(f"main_health: {state.status} {state.sha[:12]}")
    if state.failing:
        for test_id in state.failing:
            print(f"  {test_id}")
    elif state.status == "red" and state.output_tail:
        tail_lines = state.output_tail.splitlines()[-20:]
        for line in tail_lines:
            print(f"  | {line}")
    return 0


def _lanes_role_engine_map(cfg: Any) -> dict[str, str]:
    from issuesmith.queue import resolve_engine

    return {ph.role: resolve_engine(ph.name) for ph in cfg.phases}


def _lanes_parser() -> ContractParser:
    parser = ContractParser(command="lanes")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_check = sub.add_parser("check")
    p_check.add_argument("--apply", action="store_true")
    p_check.add_argument("--json", action="store_true")
    p_check.add_argument("--out", metavar="PATH")
    return parser


def _run_lanes_check() -> tuple[Any, bool]:
    from datetime import datetime

    from ghdag.forge import get_forge

    from issuesmith.config import ConfigError, get_config
    from issuesmith.lanes import (
        check,
        fetch_issue_views,
        load_ledger,
        select_workflow,
    )
    from issuesmith.queue import plan as queue_plan_fn
    from issuesmith.queue_store import QueueStore
    from issuesmith.quota_gate import is_github_api_low, read_github_api_state

    cfg = get_config()
    if cfg.paths.lanes is None:
        raise IssuesmithError(
            "lanes: paths.lanes is not configured",
            code="CONFIG_ERROR",
            hint="set paths.lanes in issuesmith.yaml",
        )

    ledger_path = cfg.paths.lanes
    try:
        ledger = load_ledger(ledger_path, default_api_min=cfg.api_brake.min_remaining)
    except ConfigError as exc:
        raise IssuesmithError(str(exc), code=exc.code, hint=exc.hint) from exc

    ledger = select_workflow(ledger, cfg.label_namespace)

    now = datetime.now().astimezone()
    client = get_forge()
    snapshot = QueueStore().snapshot()
    audit_path = cfg.paths.exec_jsonl.parent / "audit.jsonl"
    api_state = read_github_api_state(audit_path)
    api_low = is_github_api_low(api_state, ledger.api_min_remaining, now)

    issue_numbers: set[int] = set(ledger.hold) | set(ledger.backlog)
    for nums in ledger.lanes.values():
        issue_numbers.update(nums)

    issues = fetch_issue_views(client, issue_numbers)

    queue_plan = None
    if not api_low:
        queue_plan = queue_plan_fn(QueueStore(), client, now=now)

    api_remaining = api_state.remaining if api_state is not None else None
    role_engine_map = _lanes_role_engine_map(cfg)
    lane_check = check(
        ledger,
        snapshot,
        issues,
        cfg,
        now,
        client=client,
        role_engine_map=role_engine_map,
        queue_plan=queue_plan,
        api_remaining=api_remaining,
        api_low=api_low,
    )
    return lane_check, api_low


def lanes_check_payload() -> dict[str, Any]:
    from issuesmith.lanes import check_to_dict

    lane_check, _api_low = _run_lanes_check()
    return check_to_dict(lane_check)


def _cmd_lanes(argv: list[str]) -> int:
    from issuesmith.lanes import apply, save_report_state
    from issuesmith.queue_store import QueueStore

    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            "subcommands: check",
        )
    parser = _lanes_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed

    if args.subcmd != "check":
        return fail("UNKNOWN_COMMAND", f"unknown lanes subcommand: {args.subcmd}")

    try:
        lane_check, api_low = _run_lanes_check()
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint, output_json=args.json)

    from issuesmith.lanes import check_to_dict

    lane_plan = lane_check.plan
    apply_enqueue = getattr(args, "apply", False)
    as_json = args.json
    check_payload = check_to_dict(lane_check)
    out_path = getattr(args, "out", None)
    if out_path:
        save_report_state(Path(str(out_path)), check_payload)
    if apply_enqueue and not api_low and not lane_plan.halt:
        apply(lane_plan, QueueStore())
    if as_json:
        print(json.dumps(check_payload, ensure_ascii=False))
        return 0
    for entry in lane_plan.enqueue:
        print(f"enqueue #{entry['issue']} phase={entry['phase']} lane={entry.get('lane')}")
    for entry in lane_plan.escalations:
        print(f"escalation {entry['kind']}")
    return 0


def _preexisting_failures_parser() -> ContractParser:
    parser = ContractParser(command="preexisting-failures")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _cmd_preexisting_failures(argv: list[str]) -> int:
    from issuesmith.preexisting_failures import records_payload

    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            "subcommands: list",
        )
    parser = _preexisting_failures_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed

    records = records_payload()
    if args.as_json:
        print(json.dumps(records, ensure_ascii=False))
        return 0
    if not records:
        print("no preexisting failures recorded")
        return 0
    for record in records:
        print(f"{record.get('recorded_at')} {record.get('target_repo')} {record.get('test_id')}")
    return 0


def _rehearse_parser() -> ContractParser:
    parser = ContractParser(command="rehearse")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    check = sub.add_parser("check-steps")
    check.add_argument("--config", type=Path, default=None, dest="config_path")
    check.add_argument("--json", action="store_true")
    return parser


def _format_rehearse_line(result: object) -> str:
    from issuesmith.ops.rehearse import ScenarioResult

    assert isinstance(result, ScenarioResult)
    gates = ",".join(result.skipped_gates)
    line = (
        f"step_id={result.step_id} scenario={result.scenario} "
        f"expected={result.expected} actual={result.actual} "
        f"matched={'true' if result.matched else 'false'} "
        f"skipped_gates={gates}"
    )
    if result.detail:
        line += f" detail={result.detail}"
    return line


def _rehearse_results_dict(results: Sequence[Any]) -> dict[str, Any]:
    return {
        "results": [
            {
                "step_id": r.step_id,
                "scenario": r.scenario,
                "expected": r.expected,
                "actual": r.actual,
                "matched": r.matched,
                "skipped_gates": list(r.skipped_gates),
                "detail": r.detail,
            }
            for r in results
        ]
    }


def rehearse_check_steps_payload(config: str | None = None) -> dict[str, Any]:
    from issuesmith.config import ConfigError
    from issuesmith.ops import rehearse as rehearse_mod

    # Rehearsal mutates the environment; restore it exactly so a long-lived server is unchanged.
    try:
        with env_vars.snapshot():
            results = rehearse_mod.rehearse_check_steps(Path(config) if config else None)
    except ConfigError:
        raise
    except Exception as exc:
        raise IssuesmithError(f"rehearse check-steps failed: {exc}", code="FAILED") from exc
    return _rehearse_results_dict(results)


_REHEARSE_FAILED_HINT = (
    "check that the --config file loads (issuesmith config show) "
    "and that each check_of step module can be imported"
)


def _cmd_rehearse(argv: list[str]) -> int:
    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            "subcommands: check-steps",
        )
    parser = _rehearse_parser()
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    parsed = _parse_args(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.subcmd != "check-steps":
        return fail("UNKNOWN_COMMAND", f"unknown rehearse subcommand: {args.subcmd}")

    from issuesmith.ops import rehearse as rehearse_mod

    try:
        results = rehearse_mod.rehearse_check_steps(args.config_path)
    except Exception as exc:
        from issuesmith.config import ConfigError

        if isinstance(exc, ConfigError):
            if args.json:
                fail(exc.code, exc.message, exc.hint, output_json=True)
                return ERROR_EXIT["CONFIG_ERROR"]
            return fail("CONFIG_ERROR", str(exc))
        if args.json:
            return fail(
                "FAILED",
                f"rehearse check-steps failed: {exc}",
                _REHEARSE_FAILED_HINT,
                output_json=True,
            )
        return fail("FAILED", f"rehearse check-steps failed: {exc}")

    if not results:
        if args.json:
            print(json.dumps({"results": []}, ensure_ascii=False))
        else:
            print("target=none result=ok")
        return 0

    if args.json:
        print(json.dumps(_rehearse_results_dict(results), ensure_ascii=False))
    else:
        for row in results:
            print(_format_rehearse_line(row))

    if any(r.actual == "unsupported" for r in results):
        return 1
    if not all(r.matched for r in results):
        return 1
    return 0


def _cmd_mcp(argv: list[str]) -> int:
    if argv:
        return fail(
            "INVALID_VALUE",
            "mcp takes no arguments",
            "run: issuesmith mcp",
        )
    from issuesmith.mcp import serve

    serve(sys.stdin, sys.stdout)
    return 0


def _parser_leaves(parser: argparse.ArgumentParser, prefix: tuple[str, ...]) -> set[tuple[str, ...]]:
    leaves: set[tuple[str, ...]] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in (action.choices or {}).items():
                leaves |= _parser_leaves(sub, (*prefix, name))
    return leaves or {prefix}


def leaf_commands() -> set[tuple[str, ...]]:
    """Every runnable command as a tuple of words, e.g. ``("queue", "enqueue")``.

    A command with subcommands contributes its subcommands, not itself; the first
    words are exactly the keys of ``_HANDLERS``.
    """
    from issuesmith import engine as engine_module
    from issuesmith import queue as queue_module

    parsers: dict[str, Any] = {
        "queue": queue_module.build_parser,
        "engine": engine_module.build_parser,
        "andon": _andon_parser,
        "deps": _deps_parser,
        "labels": _labels_parser,
        "milestone": _milestone_parser,
        "config": _config_parser,
        "lanes": _lanes_parser,
        "preexisting-failures": _preexisting_failures_parser,
        "rehearse": _rehearse_parser,
    }
    leaves: set[tuple[str, ...]] = set()
    for cmd in _HANDLERS:
        if cmd == "metrics":
            leaves |= {("metrics", "rework"), ("metrics", "leadtime")}
        elif cmd in parsers:
            leaves |= _parser_leaves(parsers[cmd](), (cmd,))
        else:
            leaves.add((cmd,))
    return leaves


def _read_only_allowed(args: list[str]) -> bool:
    if not args:
        return False
    cmd = args[0]
    if len(args) >= 2 and args[1] in {"-h", "--help"}:
        return cmd in _READ_ONLY_HELP_COMMANDS
    if cmd in _READ_ONLY_COMMANDS:
        return True
    if cmd == "verify" and "--body-file" in args:
        return True
    if cmd == "gh":
        return len(args) >= 3 and (args[1], args[2]) in _READ_ONLY_GH
    allowed = _READ_ONLY_SUBCOMMANDS.get(cmd)
    if allowed is not None:
        return len(args) >= 2 and args[1] in allowed
    return False


_HANDLERS = {
    "context": _run_context,
    "gate-preflight": _run_gate_preflight,
    "verify": _cmd_verify,
    "queue": _cmd_queue,
    "deps": _cmd_deps,
    "tier": _cmd_tier,
    "comments": _cmd_comments,
    "gh": _cmd_gh,
    "engine": _cmd_engine,
    "dispatch": _cmd_dispatch,
    "publish": _cmd_publish,
    "labels": _cmd_labels,
    "doctor": _cmd_doctor,
    "version-bump": _cmd_version_bump,
    "resume": _cmd_resume,
    "convert-to-milestone": _cmd_convert_to_milestone,
    "andon": _cmd_andon,
    "milestone": _cmd_milestone,
    "config": _cmd_config,
    "observe": _cmd_observe,
    "metrics": _cmd_metrics,
    "main-health": _cmd_main_health,
    "tick": _cmd_tick,
    "lanes": _cmd_lanes,
    "preexisting-failures": _cmd_preexisting_failures,
    "rehearse": _cmd_rehearse,
    "mcp": _cmd_mcp,
}


_COMMAND_USAGE: dict[str, str] = {
    "comments": """\
usage: issuesmith comments

Reads a JSON object from stdin.
""",
    "context": """\
usage: issuesmith context <issue_number>
""",
    "dispatch": """\
usage: issuesmith dispatch <step_id> [key=value ...]
""",
    "gh": """\
usage: issuesmith gh <gh-args...>

Arguments are passed through to ghdag.github_cli.
""",
    "main-health": """\
usage: issuesmith main-health [--rerun] [--json]

Runs observe.main_health.command on the base branch and writes state.
--rerun  run the command even when the base commit equals the saved state
--json   print one JSON object (errors as JSON too)
""",
    "mcp": """\
usage: issuesmith mcp

Stdio MCP server. Takes no arguments.
""",
    "metrics": """\
usage: issuesmith metrics <subcommand> ...

subcommands:
  rework [--since YYYY-MM-DD] [--issue N] [--audit PATH] [--json]
  leadtime [--since YYYY-MM-DD] [--issue N] [--json]
""",
    "tick": """\
usage: issuesmith tick --all

Runs one pass over the current line and every line_configs line, each step in a
child process, then exits.
""",
    "tier": """\
usage: issuesmith tier <step> ... [--json]

Arguments are passed on to the step's tier checker. With --json, prints
{"step_id": ..., "tier": ...} instead of the bare tier word.
""",
    "verify": """\
usage: issuesmith verify <step> <issue>
       issuesmith verify <step> [<issue>] --body-file <file> [--labels-file <file>] [--prev-report <file>] [--json]
""",
}


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        command_hint = ", ".join(sorted(_HANDLERS))
        raise SystemExit(fail("MISSING_ARGUMENT", "command required", f"commands: {command_hint}"))
    if args[0] in {"-h", "--help"}:
        print(_USAGE, end="")
        raise SystemExit(0)
    cmd, *rest = args
    handler = _HANDLERS.get(cmd)
    if handler is None:
        command_hint = ", ".join(sorted(_HANDLERS))
        near = unknown_command_hint("issuesmith", cmd, sorted(_HANDLERS))
        hint = near if near is not None else f"commands: {command_hint}"
        raise SystemExit(fail("UNKNOWN_COMMAND", f"unknown command: {cmd}", hint))
    read_only = env_vars.read_only()
    if read_only and not _read_only_allowed(args):
        fragment = " ".join(args[:2]) if len(args) >= 2 else cmd
        raise SystemExit(
            fail(
                "READ_ONLY",
                f"{fragment} is not allowed in read-only mode",
                "this process was started read-only (ISSUESMITH_READ_ONLY); "
                "report the finding instead of running it",
            )
        )
    if rest and rest[0] in {"-h", "--help"} and cmd in _COMMAND_USAGE:
        print(_COMMAND_USAGE[cmd], end="")
        raise SystemExit(0)
    try:
        rc = handler(rest)
    except GhdagError as exc:
        err_hint = exc.hint
        if not err_hint and getattr(exc, "status_code", None) == 404:
            from ghdag.forge import GitHubApiError

            if isinstance(exc, GitHubApiError):
                err_hint = _NOT_FOUND_HINT
        rc = fail(
            exc.code,
            exc.message,
            err_hint,
            output_json=("--json" in args),
        )
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
