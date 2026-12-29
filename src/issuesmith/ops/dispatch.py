#!/usr/bin/env python3
"""issuesmith-dispatch.py — live re-render runner for shell dispatch bodies (#2595 / #2596).

ghdag renders a shell order with string.Template at enqueue time and freezes it
to a file. LLM templates (m2-compact.md etc.) and scripts/ are read from disk at
run time, so changing a template contract while a DAG is in flight causes a
"frozen old dispatch x live new template" skew (the M2 stalls in #2591 / #2585).

This runner turns the frozen order into a trampoline that only passes variable
values, and re-renders the dispatch body (workflows/issuesmith/<step>.md) **at
run time** with the same semantics as ghdag (string.Template.substitute plus an
undefined-variable check), then runs it. The dispatch body, LLM templates and
scripts are therefore always read from the same tree at the same point in time.

Usage:
    python3 scripts/issuesmith-dispatch.py <step_id> [key=value ...] [context_file=PATH]

``context_file=PATH`` names a UTF-8 JSON object of string pairs merged into the context
(for text too large for one argv entry); the file is deleted after it is read.

Exit code: the exit code of the rendered dispatch body (bash -o pipefail) as is;
2 for an undefined variable or a missing template.
"""

from __future__ import annotations

import contextvars
import hashlib
import importlib
import inspect
import json
import logging
import os
import string
import subprocess
import sys
import tempfile
import traceback
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ghdag.forge import get_forge

from issuesmith import env as env_vars
from issuesmith.andon import AndonRecord, redesign_options
from issuesmith.andon import raise_step_andon as _raise_andon
from issuesmith.cli_errors import fail
from issuesmith.config import REPAIR_STEP_ID, StepConfig, get_config
from issuesmith.contract import Andon, LabelWriteForbidden, StepContext, StepResult, StepVerdict
from issuesmith.engine import RetrySignal, emit_pipeline_reply, write_reply_block
from issuesmith.forge_guard import guard_step_forge
from issuesmith.gate_registry import Violation
from issuesmith.scope_gate import parse_allow_paths_from_ctx

_step_body_active: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_step_body_active", default=False
)


def step_body_active() -> bool:
    """True while dispatch is executing a step module body (not bash-only steps)."""
    return _step_body_active.get()

logger = logging.getLogger(__name__)

_LAZY_SETTINGS: dict[str, Callable[[Any], Any]] = {
    "REPO_ROOT": lambda c: c.root,
    "TEMPLATE_DIR": lambda c: c.paths.template_dir,
}


def __getattr__(name: str) -> Any:
    try:
        resolver = _LAZY_SETTINGS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return resolver(get_config())


def _setting(name: str) -> Any:
    return _LAZY_SETTINGS[name](get_config())


# None = use get_config().steps. Tests may set a dict (incl. {}) to override.
_STEP_MODULES: dict[str, str] | None = None


def _failed_step_for_context(step_id: str, context: Mapping[str, str]) -> str:
    if step_id == REPAIR_STEP_ID:
        origin = str(context.get("repair_step_origin") or "").strip()
        return origin or step_id
    return step_id


def _rule_ids_sorted(rule_ids: Collection[str]) -> list[str]:
    return sorted({str(r) for r in rule_ids if r})


def _make_andon_facts(
    *,
    step_id: str,
    context: Mapping[str, str],
    trigger: str,
    rule_ids: Collection[str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "failed_step": _failed_step_for_context(step_id, context),
        "trigger": trigger,
        "rule_ids": _rule_ids_sorted(rule_ids or ()),
    }
    if extra:
        for key, value in extra.items():
            if value is not None:
                facts[key] = value
    return facts


def resolve_step_config(step_id: str) -> StepConfig:
    """Resolve step_id → StepConfig from config.steps (unregistered → empty StepConfig)."""
    if _STEP_MODULES is not None:
        if step_id in _STEP_MODULES:
            module = _STEP_MODULES[step_id]
            cfg = get_config().steps.get(step_id)
            template = cfg.template if cfg is not None else None
            return StepConfig(module=module, template=template)
        return StepConfig()

    steps = get_config().steps
    if step_id in steps:
        return steps[step_id]
    return StepConfig()


def parse_context(args: list[str]) -> dict[str, str]:
    context: dict[str, str] = {}
    for arg in args:
        if "=" not in arg:
            raise ValueError(f"not in key=value form: {arg!r}")
        key, value = arg.split("=", 1)
        context[key] = value
    return context


def expand_context_file(context: dict[str, str]) -> dict[str, str]:
    """Merge the JSON file named by ``context_file`` into ``context`` and delete it."""
    if "context_file" not in context:
        return context
    path = Path(context["context_file"])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read context file {str(path)!r}: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError(f"context file {str(path)!r} must be a JSON object of strings")
    merged = {k: v for k, v in context.items() if k != "context_file"}
    merged.update(data)
    try:
        path.unlink()
    except OSError:
        pass
    return merged


def render(step_id: str, context: dict[str, str], template_dir: Path | None = None) -> tuple[str, str]:
    """Render the template with ghdag semantics; return (body, first 12 hex of the template sha256)."""
    template_path = (template_dir or _setting("TEMPLATE_DIR")) / f"{step_id}.md"
    if not template_path.exists():
        raise FileNotFoundError(f"template file not found: {template_path}")
    text = template_path.read_text(encoding="utf-8")
    tmpl = string.Template(text)
    missing = sorted(set(tmpl.get_identifiers()) - set(context))
    if missing:
        raise KeyError(
            f"template render error ({template_path}): undefined variables: {missing}, "
            f"available keys: {sorted(context)}"
        )
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return tmpl.substitute(context), digest


def _workflow_name(context: dict[str, str]) -> str:
    """Resolve workflow name for andon ids; default to configured label_namespace."""
    name = context.get("workflow_name", "")
    if name:
        return name
    return get_config().label_namespace


def _context_to_step(context: dict[str, str]) -> StepContext:
    return StepContext(
        issue_number=context.get("issue_number", ""),
        base_branch=context.get("base_branch", ""),
        handler_name=context.get("handler_name", ""),
        is_cross_repo=context.get("is_cross_repo", "false"),
        target_clone_path=context.get("target_clone_path", ""),
        source=context.get("source", ""),
        workflow_name=context.get("workflow_name", ""),
        worktree_path=context.get("worktree_path", ""),
        target_worktree_path=context.get("target_worktree_path", ""),
        branch=context.get("branch", ""),
        target_repo=context.get("target_repo", ""),
        allow_paths=context.get("allow_paths", ""),
        pipeline_id=context.get("pipeline_id", ""),
        host_worktree_path=context.get("host_worktree_path", ""),
        has_host_changes=context.get("has_host_changes", ""),
        host_allow_paths=context.get("host_allow_paths", ""),
        issue_repo=context.get("issue_repo", ""),
        execution_constraints=context.get("execution_constraints", ""),
        repair_violations=context.get("repair_violations", ""),
        repair_step_origin=context.get("repair_step_origin", ""),
        repair_violation_summary=context.get("repair_violation_summary", ""),
        repair_widen_candidates=context.get("repair_widen_candidates", ""),
        repair_base_failures=context.get("repair_base_failures", ""),
        derived_allow_paths=context.get("derived_allow_paths", ""),
        repair_history=context.get("repair_history", ""),
    )


def _call_step_run(mod: object, ctx: StepContext, step: StepConfig):
    """Call the step's ``run`` exactly once, as ``run(ctx, step)`` or ``run(ctx)``."""
    run_fn = getattr(mod, "run")
    try:
        inspect.signature(run_fn).bind(ctx, step)
    except TypeError:  # run() does not accept a second positional argument
        return run_fn(ctx)
    return run_fn(ctx, step)


def _is_check_of_target(step_id: str) -> bool:
    return any(
        conf.check_of == step_id for conf in get_config().steps.values()
    )


def _violations_from_redo_payload(payload: dict) -> list:
    from issuesmith.gate_registry import Violation

    out: list = []
    for item in payload.get("violations") or []:
        if not isinstance(item, dict):
            continue
        out.append(
            Violation(
                rule_id=str(item.get("rule_id") or ""),
                severity="fail",
                message=str(item.get("message") or ""),
                location=str(item.get("location") or "") or None,
                auto_fixable=False,
                fix_hint=None,
            )
        )
    return out


def _maybe_redo_maker_repair(step_id: str, context: dict[str, str]) -> int | None:
    """On redo attempt >= 2, run repair from the check step's reason result."""
    from issuesmith.ops.redo_check import read_redo_env, read_redo_section

    if not _is_check_of_target(step_id):
        return None
    redo = read_redo_env()
    if redo is None or redo.attempt < 2 or redo.reason_path is None:
        return None
    payload = read_redo_section(redo.reason_path)
    if payload is None or not payload.get("violations"):
        return None
    violations = _violations_from_redo_payload(payload)
    if not violations:
        return None
    origin = str(payload.get("step") or step_id)
    rc = _run_repair_step(violations, origin, context)
    if rc is not None:
        return rc
    write_reply_block(outcome="ok", code=f"{step_id.upper()}_DONE")
    return 0


def _try_python_step(step_id: str, context: dict[str, str]) -> int | None:
    repair_rc = _maybe_redo_maker_repair(step_id, context)
    if repair_rc is not None:
        return repair_rc

    step = resolve_step_config(step_id)
    if not step.module:
        return None

    try:
        mod = importlib.import_module(step.module)
    except ImportError as exc:
        summary = (
            f"step {step_id}: module {step.module} could not be imported: {exc}"
        )
        broken = StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="step.module_import_failed", summary=summary),
        )
        return map_step_result(broken, step_id=step_id, context=context)

    if not hasattr(mod, "run"):
        summary = f"step {step_id}: module {step.module} has no run()"
        broken = StepResult(status="andon", andon=Andon(kind="broken", rule_id="step.module_no_run", summary=summary))
        return map_step_result(broken, step_id=step_id, context=context)

    print(
        f"[issuesmith-dispatch] python-step step={step_id} module={step.module}",
        file=sys.stderr,
    )
    token = _step_body_active.set(True)
    try:
        # Only the step body runs guarded: the runner's own label projection, andon and
        # comments below happen outside (#4807).
        with guard_step_forge(step_id, get_config().label_write_guard):
            result = _call_step_run(mod, _context_to_step(context), step)
    except LabelWriteForbidden as exc:
        result = StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="step.label_write_forbidden", summary=str(exc)),
        )
    finally:
        _step_body_active.reset(token)
    return map_step_result(result, step_id=step_id, context=context)


def _run_bash_step(step_id: str, context: dict[str, str]) -> int:
    body, digest = render(step_id, context)
    print(f"[issuesmith-dispatch] live-render step={step_id} template_sha={digest}", file=sys.stderr)
    fd, path = tempfile.mkstemp(prefix=f"issuesmith-{step_id}-", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        proc = subprocess.run(["bash", "-o", "pipefail", path], cwd=str(_setting("REPO_ROOT")))
        return proc.returncode
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _issue_number(context: dict[str, str]) -> int | None:
    try:
        return int(context.get("issue_number") or "0") or None
    except ValueError:
        return None


def _refresh_allow_paths(context: dict[str, str]) -> None:
    """Replace frozen ``allow_paths`` from the current Issue body when safe."""
    from issuesmith import context_hook

    issue_num = _issue_number(context)
    if issue_num is None:
        logger.warning(
            "dispatch: allow_paths not refreshed; issue_number missing in context",
        )
        return

    frozen_allow = context.get("allow_paths", "")

    try:
        data = get_forge().issue_get(issue_num, fields=["body"])
        raw_body = data.get("body")
        if not isinstance(raw_body, str) or not raw_body.strip():
            logger.warning(
                "dispatch: allow_paths not refreshed for issue #%s; empty issue body",
                issue_num,
            )
            return
        body = raw_body.strip()
    except Exception as exc:
        logger.warning(
            "dispatch: allow_paths not refreshed for issue #%s; issue_get failed: %s",
            issue_num,
            exc,
        )
        return

    try:
        metadata = context_hook.parse_issue_metadata(body)
    except Exception as exc:
        logger.warning(
            "dispatch: allow_paths not refreshed for issue #%s; YAML parse failed: %s",
            issue_num,
            exc,
        )
        return

    violations = context_hook.validate_context_hook_security(
        metadata,
        enforce_empty_allow_paths=False,
    )
    if violations:
        logger.warning(
            "dispatch: allow_paths not refreshed for issue #%s; metadata validation failed: %s",
            issue_num,
            violations[0].message,
        )
        return

    fresh_allow = context_hook.format_allow_paths(metadata)
    if not fresh_allow:
        logger.warning(
            "dispatch: allow_paths not refreshed for issue #%s; "
            "allow_paths missing or empty in Issue body",
            issue_num,
        )
        return

    if fresh_allow != frozen_allow:
        context["allow_paths"] = fresh_allow
        n_paths = sum(1 for ln in fresh_allow.splitlines() if ln.strip())
        print(
            f"dispatch: allow_paths refreshed from the Issue body ({n_paths} paths)",
            file=sys.stderr,
        )

    for key in ("target_repo", "base_branch"):
        frozen_val = (context.get(key) or "").strip()
        if key == "base_branch":
            body_val = str(metadata.get("base_branch", "main"))
        else:
            body_val = str(metadata.get("target_repo") or "")
        if body_val and frozen_val and body_val != frozen_val:
            logger.warning(
                "dispatch: %s changed in the Issue since dispatch (%s -> %s); keeping %s",
                key,
                frozen_val,
                body_val,
                frozen_val,
            )


def map_step_result(
    result: StepResult,
    *,
    step_id: str,
    context: dict[str, str],
    verdicts: list[StepVerdict] | None = None,
    step_cfg: StepConfig | None = None,
    _repair_count: int = 0,
) -> int:
    """Map a StepResult to an exit code, printing PIPELINE_STATUS markers as side effects.

    done  → evaluate requires, then exit 0 + print PIPELINE_STATUS; the final step of a
            phase projects ``<phase>-done``
    retry → raise RetrySignal (caught by main(), exits 0 after deferring)
    andon → call raise_andon + exit 1

    If result.irreversible and any verdict in verdicts is not passed, the
    result is overridden to andon(broken) regardless of the original status.

    step_cfg: if None, resolved lazily from step_id (for testing, pass explicitly).
    _repair_count: initial repair count (used in tests to simulate max_repairs state).
    """
    if not isinstance(result, StepResult):
        raise TypeError(
            f"step {step_id} must return StepResult, got {type(result).__name__}"
        )
    irreversible = result.irreversible
    status = result.status
    markers = result.markers
    retry = result.retry
    andon = result.andon

    # Gate check for irreversible steps
    if irreversible and verdicts and not all(v.passed for v in verdicts):
        andon = Andon(kind="broken", rule_id="step.irreversible_gate_failed")
        status = "andon"

    if status == "retry":
        assert retry is not None, "StepResult(status='retry') must set retry="
        raise retry

    if status == "andon":
        if andon is not None:
            issue_num = int(context.get("issue_number") or "0")
            workflow = _workflow_name(context)
            summary = andon.summary or f"step {step_id} raised andon {andon.kind}"
            contract_rule = andon.rule_id or ""
            full_andon = AndonRecord(
                id=f"{workflow}:{issue_num}:{step_id}:0",
                kind=andon.kind,
                issue=issue_num,
                step=step_id,
                summary=summary,
                rule_id=contract_rule,
                options=list(andon.options or []),
                facts={
                    **andon.facts,
                    **_make_andon_facts(
                        step_id=step_id,
                        context=context,
                        trigger="step",
                        rule_ids=[contract_rule] if contract_rule else (),
                    ),
                },
            )
            _raise_andon(get_forge(), full_andon)
        return 1

    # Evaluate StepConfig.requires then accepts before emitting markers (#3626 / #4886).
    # Repair step: skip requires evaluation (re-evaluation is done by the caller loop).
    cfg = step_cfg if step_cfg is not None else resolve_step_config(step_id)
    if cfg.check_of:
        from issuesmith.ops.redo_check import run_check

        return run_check(step_id, cfg, context)

    if cfg.requires and step_id != REPAIR_STEP_ID:
        rc = run_requires_loop(
            cfg, step_id, context, repair_count=_repair_count
        )
        if rc is not None:
            return rc

    if cfg.accepts and step_id != REPAIR_STEP_ID:
        rc = run_requires_loop(
            cfg, step_id, context, origin="accepts"
        )
        if rc is not None:
            return rc

    print_derived_allow_paths(context)
    if len(markers) > 1:
        emit_pipeline_reply("DISPATCH_FAILED")
        return 1
    if len(markers) == 1:
        emit_pipeline_reply(markers[0], outcome="ok")
    return 0


# ---------------------------------------------------------------------------
# Requires evaluation and repair loop (#3626)
# ---------------------------------------------------------------------------


def _derived_allow_paths(context: dict[str, str]) -> list[str]:
    """Return derived allow_paths (#3756) stored newline-separated in context."""
    raw = context.get("derived_allow_paths", "")
    return [p.strip() for p in raw.splitlines() if p.strip()]


def print_derived_allow_paths(context: Mapping[str, str]) -> None:
    """Print derived_allow_paths block before PIPELINE_STATUS when non-empty (#7401)."""
    derived = [
        p.strip()
        for p in context.get("derived_allow_paths", "").splitlines()
        if p.strip()
    ]
    if not derived:
        return
    print("derived_allow_paths:")
    for path in derived:
        print(f"  - {path}")


def _abs_under_config(path: Path) -> Path:
    if path.is_absolute():
        return path
    return get_config().root / path


def _worktree_head_sha(context: dict[str, str]) -> str:
    path_str = (
        context.get("worktree_path") or context.get("target_worktree_path") or ""
    ).strip()
    if not path_str:
        return ""
    root = _abs_under_config(Path(path_str))
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _collect_flaky_test_cases(gates: dict[str, object]) -> list:
    """Gather structured flaky detections from tests gates (#8993)."""
    from issuesmith.flaky_tests import FlakyTestCase
    from issuesmith.gates.command import CommandTestsGate

    cases: list[FlakyTestCase] = []
    for gate in gates.values():
        if isinstance(gate, CommandTestsGate) and gate.flaky_tests:
            cases.extend(gate.flaky_tests)
    return cases


def _record_review_reverts(
    gates: dict[str, object], step_id: str, issue_num: int
) -> None:
    """Append review_change_reverted metrics after requires evaluation (#10369)."""
    from issuesmith.gates.review import ReviewGate
    from issuesmith.metrics_events import append_event

    try:
        path = get_config().paths.metrics
        for gate in gates.values():
            if not isinstance(gate, ReviewGate) or gate.reverted is None:
                continue
            rev = gate.reverted
            append_event(
                path,
                {
                    "event": "review_change_reverted",
                    "step": step_id,
                    "issue": issue_num,
                    "pre": rev.pre,
                    "post": rev.post,
                    "verdict": rev.verdict,
                    "remote_reverted": rev.remote_reverted,
                },
            )
    except Exception as exc:
        logger.debug(
            "review_change_reverted metrics not recorded step=%s issue=#%s: %s",
            step_id,
            issue_num,
            exc,
        )
        pass


def _emit_preexisting_failure_blocks(
    gates: dict[str, object],
    context: dict[str, str],
) -> None:
    """Print machine-readable preexisting-failure blocks to stdout (#9981)."""
    from issuesmith.gates.command import CommandTestsGate
    from issuesmith.preexisting_failures import PreexistingReport, format_block

    failures = []
    for gate in gates.values():
        if isinstance(gate, CommandTestsGate) and gate.preexisting_failures:
            failures.extend(gate.preexisting_failures)
    if not failures:
        return

    target_repo = (context.get("target_repo") or "").strip()
    if not target_repo:
        from issuesmith.config import get_config

        target_repo = get_config().repo
    base_branch = context.get("base_branch", "main")
    report = PreexistingReport(
        target_repo=target_repo,
        base_branch=base_branch,
        failures=tuple(failures),
    )
    print(file=sys.stdout)
    print(format_block(report), end="", file=sys.stdout)


def _record_flaky_from_gates(
    cases: list,
    context: dict[str, str],
    step_id: str,
) -> None:
    """Persist flaky test detections after requires evaluation (#8993)."""
    from issuesmith.flaky_tests import record_flaky_tests

    if not cases:
        return

    from datetime import datetime, timezone

    # Best-effort: recording must never change the requires outcome (AC-12).
    try:
        issue_num = int(context.get("issue_number") or "0")
        target_repo = (context.get("target_repo") or "").strip()
        if not target_repo:
            from issuesmith.config import get_config

            target_repo = get_config().repo
        base_branch = context.get("base_branch", "main")
        source_sha = _worktree_head_sha(context)
        occurred_at = datetime.now(timezone.utc)
        errors = record_flaky_tests(
            cases,
            source_issue=issue_num,
            source_step=step_id,
            source_sha=source_sha,
            target_repo=target_repo,
            base_branch=base_branch,
            occurred_at=occurred_at,
            forge=get_forge(),
        )
    except Exception as exc:
        errors = [f"recording failed: {exc}"]
    for message in errors:
        print(f"[issuesmith-dispatch] flaky_tests: {message}", file=sys.stderr)


def _merge_derived_allow_paths(context: dict[str, str], gates: dict[str, object]) -> None:
    """Union CommandTestsGate.derived_allow_paths into context in place (#3756)."""
    from issuesmith.gates.command import CommandTestsGate

    merged = set(_derived_allow_paths(context))
    for gate in gates.values():
        if isinstance(gate, CommandTestsGate):
            merged.update(gate.derived_allow_paths)
    if merged:
        context["derived_allow_paths"] = "\n".join(sorted(merged))


def _build_requires_gates(
    requires: tuple[str, ...],
    context: dict[str, str],
    step_id: str = "",
) -> dict[str, object]:
    """Build gate instances for requires evaluation from context via GATE_REGISTRY."""
    from issuesmith.config import ConfigError
    from issuesmith.gates import GateBuildContext, GateBuildError, resolve_gate

    worktree_path_str = (
        context.get("worktree_path") or context.get("target_worktree_path") or ""
    )
    base_branch = context.get("base_branch", "main")
    allow_paths_raw = context.get("allow_paths", "")
    allow_paths = [
        p.lstrip("- ").strip()
        for p in allow_paths_raw.splitlines()
        if p.strip()
    ]
    worktree_path = (
        _abs_under_config(Path(worktree_path_str)) if worktree_path_str else None
    )
    build_ctx = GateBuildContext(
        worktree_path=worktree_path,
        allow_paths=allow_paths,
        base_branch=base_branch,
        derived_allow_paths=tuple(_derived_allow_paths(context)),
        step_id=step_id,
        variables=dict(context),
    )

    gates: dict[str, object] = {}
    for gate_id in requires:
        try:
            entry = resolve_gate(gate_id)
        except ConfigError as exc:
            raise GateBuildError(str(exc)) from exc
        try:
            gates[gate_id] = entry.build(build_ctx)
        except GateBuildError:
            raise
        except Exception as exc:
            raise GateBuildError(
                f"gate {gate_id!r} could not be built: {exc}"
            ) from exc

    return gates


def _fetch_fresh_issue_body(context: dict[str, str]) -> str:
    """Always fetch issue body from forge (no context cache); falls back to context on failure."""
    raw_issue = context.get("issue_number", "")
    if not raw_issue:
        return context.get("issue_body", "")
    try:
        issue_num = int(raw_issue)
    except ValueError:
        return context.get("issue_body", "")
    try:
        data = get_forge().issue_get(issue_num, fields=["body"])
        body = str(data.get("body") or "")
        reason = "empty_body"
    except Exception as exc:
        body = ""
        reason = type(exc).__name__
    if body:
        return body
    fallback = context.get("issue_body", "")
    if not fallback:
        print(
            f"[requires] issue body unavailable (issue={issue_num}, reason={reason}); "
            "body-dependent gates run with an empty body",
            file=sys.stderr,
        )
    return fallback


def fetch_issue_inputs(context: dict[str, str]) -> tuple[str, list[str]]:
    """Return (fresh issue body, labels) for gate evaluation outside dispatch (#3663)."""
    return _fetch_fresh_issue_body(context), _get_issue_labels(context)


def _get_issue_labels(context: dict[str, str]) -> list[str]:
    """Return issue labels for requires evaluation (from context cache or forge)."""
    raw = context.get("issue_labels", "")
    if raw:
        return [lbl.strip() for lbl in raw.split(",") if lbl.strip()]
    raw_issue = context.get("issue_number", "")
    if not raw_issue:
        return []
    try:
        issue_num = int(raw_issue)
    except ValueError:
        return []
    try:
        data = get_forge().issue_get(issue_num, fields=["labels"])
        labels_raw = data.get("labels") or []
        return [
            (lbl["name"] if isinstance(lbl, dict) else str(lbl))
            for lbl in labels_raw
        ]
    except Exception:
        return []


def _get_preexisting_rule_ids(
    step_cfg: StepConfig,
    context: dict[str, str],
    gates: dict[str, object],
) -> frozenset[str]:
    """Return rule_ids that are also present on the base branch (preexisting).

    Minimal implementation: evaluate gates against base-branch body if available.
    Returns frozenset() when the check cannot be performed.
    """
    return frozenset()


def _get_previous_commits(context: dict[str, str]) -> str:
    """Return git log --oneline for commits ahead of origin/<base>."""
    worktree_path_str = (
        context.get("worktree_path") or context.get("target_worktree_path") or ""
    )
    base_branch = context.get("base_branch", "main")
    if not worktree_path_str:
        return ""
    try:
        import subprocess as _sp
        proc = _sp.run(
            ["git", "log", "--oneline", f"origin/{base_branch}..HEAD"],
            capture_output=True, text=True, check=False,
            cwd=worktree_path_str,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _group_note(violations: list) -> str:
    """Return a grouping note when 2+ test failures share an exception class."""
    import re

    pattern = re.compile(r"([A-Z][a-zA-Z]*(?:Error|Exception|Warning))")
    counts: dict[str, int] = {}
    for v in violations:
        if v.rule_id == "tests.pytest_failure":
            m = pattern.search(v.message)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    if not counts:
        return ""
    exc, n = max(counts.items(), key=lambda x: x[1])
    if n < 2:
        return ""
    return (
        f"Note: {n} tests share the same root cause ({exc}). "
        f"Fix all {n} of them in a single commit before running the test suite.\n"
    )


def _repair_base_failures(violations: list, context: dict[str, str]) -> str:
    """Test ids (newline-joined) that all fail on the base branch, else ``""``."""
    if not violations or any(
        v.rule_id != "tests.junit_failure" or not v.location for v in violations
    ):
        return ""
    worktree = context.get("worktree_path") or context.get("target_worktree_path") or ""
    if not worktree:
        return ""
    try:
        from issuesmith.preexisting_failures import (
            base_failure_test_ids,
            read_records,
            record_path,
        )

        base_branch = context.get("base_branch", "main")
        proc = subprocess.run(
            ["git", "-C", worktree, "rev-parse", f"origin/{base_branch}"],
            capture_output=True, text=True, check=False,
        )
        base_commit = proc.stdout.strip()
        if proc.returncode != 0 or not base_commit:
            return ""
        target_repo = (context.get("target_repo") or "").strip() or get_config().repo
        ids = base_failure_test_ids(
            read_records(record_path(get_config())),
            target_repo=target_repo,
            base_branch=base_branch,
            base_commit=base_commit,
            test_ids=[v.location for v in violations],
        )
    except Exception:  # noqa: BLE001 — base check is best effort
        return ""
    return "\n".join(ids)


def _run_repair_step(
    violations: list,
    step_id: str,
    context: dict[str, str],
) -> int | None:
    """Launch the repair step for non-auto-fixable violations.

    Returns None to trigger re-evaluation, or a non-zero exit code to stop.
    May raise RetrySignal — callers must NOT catch it (engine retries don't
    count toward repair_count).
    """
    repair_ctx = dict(context)
    violation_lines = "\n".join(f"- {v.rule_id}: {v.message}" for v in violations)
    repair_ctx["repair_violation_summary"] = violation_lines
    widen_locs = sorted(
        {
            v.location
            for v in violations
            if v.rule_id == "pr_scope.out_of_allow" and v.location
        }
    )
    repair_ctx["repair_widen_candidates"] = "\n".join(widen_locs)
    repair_ctx["repair_base_failures"] = _repair_base_failures(violations, context)
    repair_ctx["derived_allow_paths"] = context.get("derived_allow_paths", "")
    allow_paths = parse_allow_paths_from_ctx(context.get("allow_paths", ""))
    derived = _derived_allow_paths(context)
    if derived:
        scope_line = (
            "Do not touch files outside allow_paths and derived_allow_paths.\n"
        )
    else:
        scope_line = "Do not touch files outside allow_paths.\n"
    if allow_paths:
        scope_line += "allow_paths:\n" + "".join(f"- {p}\n" for p in allow_paths)
    if derived:
        scope_line += "derived_allow_paths:\n" + "".join(f"- {p}\n" for p in derived)
    repair_ctx["repair_violations"] = (
        "Fix only the violations below with the smallest possible diff. "
        + scope_line
        + _group_note(violations)
        + violation_lines
    )
    repair_ctx["repair_step_origin"] = step_id
    repair_ctx["previous_commits"] = _get_previous_commits(context)

    rc = _try_python_step(REPAIR_STEP_ID, repair_ctx)
    if rc is None:
        # Bash fallback: mark repair active so a template that calls
        # `dispatch repair` again stops at the main() guard instead of recursing.
        with env_vars.scoped({env_vars.REPAIR_ACTIVE: "1"}):
            try:
                rc = _run_bash_step(REPAIR_STEP_ID, repair_ctx)
            except (KeyError, FileNotFoundError):
                return None  # no template → treat as success, re-evaluate
    return rc if rc != 0 else None


def _safe_record_metrics(
    event: str,
    step_id: str,
    issue_num: int,
    rule_ids: list[str] | None = None,
    *,
    origin: Literal["requires", "accepts"] = "requires",
    violations: list[Violation] | None = None,
) -> None:
    try:
        from issuesmith.repair import record_metrics

        path = get_config().paths.metrics
        params = inspect.signature(record_metrics).parameters
        kwargs: dict = {}
        if "origin" in params:
            kwargs["origin"] = origin
        if "violations" in params and violations is not None:
            kwargs["violations"] = violations
        if kwargs:
            record_metrics(path, event, step_id, issue_num, rule_ids, **kwargs)
        else:
            record_metrics(path, event, step_id, issue_num, rule_ids)
    except Exception as exc:
        logger.debug(
            "metrics %s not recorded step=%s issue=#%s: %s",
            event,
            step_id,
            issue_num,
            exc,
        )
        pass


def _deps_gated_by_admission(step_id: str) -> bool:
    """True when the step's phase waits on deps_terminal before admission."""
    from issuesmith.config import get_config

    for ph in get_config().phases:
        steps = ph.steps or (ph.entry_step,)
        if step_id in steps and "deps_terminal" in (ph.advance_when or ()):
            return True
    return False


def _deps_entry_phase(step_id: str) -> str | None:
    """Phase whose entry step is *step_id* and which waits on deps_terminal."""
    from issuesmith.config import get_config

    for ph in get_config().phases:
        if ph.entry_step == step_id and "deps_terminal" in (ph.advance_when or ()):
            return ph.name
    return None


def _park_run_for_deps(
    step_id: str,
    phase: str,
    issue_num: int,
    unmerged: list,
    *,
    origin: Literal["requires", "accepts"],
) -> int:
    """Park the run in waiting_deps at its entry step; return the exit code."""
    from issuesmith.config import get_config
    from issuesmith.resume import park_for_deps

    request_id = park_for_deps(issue_num, phase, step_id)
    deps = "\n".join(f"- {v.message}" for v in unmerged)
    print(
        f"[requires] {step_id} deps.unmerged: parked in waiting_deps "
        f"(request={request_id}): {deps}",
        file=sys.stderr,
    )
    try:
        body = get_config().language.message("prepare.parked_for_deps", deps=deps)
        get_forge().issue_comment(issue_num, body)
    except Exception as exc:
        logger.warning(
            "parked_for_deps comment not posted step=%s issue=#%s: %s",
            step_id,
            issue_num,
            exc,
        )
    _safe_record_metrics("requires_deps_deferred", step_id, issue_num, origin=origin)
    return 1


def _violation_gate_id(rule_id: str, gates: dict[str, object]) -> str | None:
    """Map a violation rule_id to its gate_id by prefix matching."""
    for gate_id in gates:
        if rule_id == gate_id or rule_id.startswith(gate_id + "."):
            return gate_id
    return None


def _violation_source_gate(v, result, gates: dict[str, object]) -> str | None:
    """Gate id that emitted this violation, from evaluation source map or prefix fallback."""
    from issuesmith.repair import RequiresResult

    if isinstance(result, RequiresResult):
        gate_id = result.source_gate.get(_violation_fingerprint(v))
        if gate_id is not None:
            return gate_id
    return _violation_gate_id(v.rule_id, gates)


def _is_violation_repairable(
    rule_id: str,
    gates: dict[str, object],
    step_id: str | None = None,
    *,
    gate_id: str | None = None,
) -> bool:
    """Return True if the gate that produced this violation allows LLM repair."""
    from issuesmith.config import ConfigError, get_config
    from issuesmith.gates import is_non_repairable_rule_id, resolve_gate

    if is_non_repairable_rule_id(rule_id):
        return False
    if rule_id == "deps.unmerged":
        if step_id and _deps_gated_by_admission(step_id):
            return _deps_entry_phase(step_id) is None
        return False
    if step_id:
        step_cfg = get_config().steps.get(step_id)
        if step_cfg and rule_id in step_cfg.andon_when:
            return False
    resolved_gate_id = gate_id if gate_id is not None else _violation_gate_id(rule_id, gates)
    if resolved_gate_id is None:
        return True
    try:
        entry = resolve_gate(resolved_gate_id)
    except ConfigError:
        return True
    if entry.input_kind == "issue":
        return False
    return entry.repairable


def _design_step_id() -> str | None:
    """First step id in config declaration order with verify=design_doc."""
    from issuesmith.config import get_config

    for step_id, step_cfg in get_config().steps.items():
        if step_cfg.verify == "design_doc":
            return step_id
    return None


def _andon_worktree(context: dict[str, str]) -> str:
    return context.get("worktree_path") or context.get("target_worktree_path") or ""


def _build_andon_options(
    blocking: list,
    step_id: str,
    *,
    resume_step: str | None = None,
    worktree_path: str = "",
) -> list[str]:
    """Build andon decision options from blocking violations.

    pr_scope.out_of_allow → widen:<file1>,<file2> (sorted, deduplicated)
    review.<step>.engine_error → resume_from_<step> at the front.
    review.<step>.model_unavailable gets no front resume (rerunning cannot help).
    Base catch-up failures (BASE_CATCH_UP_RULE_IDS) → resume_from_<step> at the front.
    Always append split and reject, after redesign for steps past the design phase.
    """
    from issuesmith.gates import BASE_CATCH_UP_RULE_IDS

    pr_scope_files = sorted({
        v.location
        for v in blocking
        if v.rule_id == "pr_scope.out_of_allow" and v.location
    })
    if worktree_path and pr_scope_files:
        from issuesmith.gates.worktree import untracked_or_ignored

        skip = untracked_or_ignored(_abs_under_config(Path(worktree_path)), pr_scope_files)
        pr_scope_files = [f for f in pr_scope_files if f not in skip]
    options: list[str] = []
    catch_up = any(v.rule_id in BASE_CATCH_UP_RULE_IDS for v in blocking)
    if catch_up:
        options.append(f"resume_from_{step_id}")
    if any(v.rule_id == f"review.{step_id}.engine_error" for v in blocking) and not catch_up:
        options.append(f"resume_from_{step_id}")
    if resume_step and not (catch_up and resume_step == step_id):
        options.append(f"resume_from_{resume_step}")
    if pr_scope_files:
        options.append(f"widen:{','.join(pr_scope_files)}")
    options.extend([*redesign_options(step_id), "split", "reject"])
    return options


def _format_pass_summary(step_id: str, gates: dict[str, object], violations: list) -> str:
    """One-line per-gate violation counts for a passing requires evaluation."""
    counts = dict.fromkeys(gates, 0)
    for v in violations:
        gate_id = _violation_gate_id(v.rule_id, gates)
        if gate_id is not None:
            counts[gate_id] += 1
    return f"[requires] {step_id} pass: " + " ".join(f"{g}={n}" for g, n in counts.items())


_MAX_AUTO_FIX_ROUNDS = 2
_WAIVABLE_AT_AUTO_FIX_LIMIT = frozenset({"base_freshness.behind_base"})


def _violation_fingerprint(v) -> tuple[str, str, str]:
    return (v.rule_id, v.location or "", v.message)


_WORKTREE_HEAD_UNREADABLE = "\x00"


_REPAIR_HISTORY_DIFF_MAX_LINES = 200


def _repair_history_entry(round_no: int, violations: list[Violation], diff: str) -> str:
    lines = [f"### Repair {round_no}"]
    for v in violations:
        if v.location:
            lines.append(f"- {v.rule_id} ({v.location}): {v.message}")
        else:
            lines.append(f"- {v.rule_id}: {v.message}")
    if not diff:
        lines.append("Diff: (none)")
    else:
        diff_lines = diff.splitlines()
        lines.append("Diff:")
        lines.append("```diff")
        if len(diff_lines) > _REPAIR_HISTORY_DIFF_MAX_LINES:
            lines.extend(diff_lines[:_REPAIR_HISTORY_DIFF_MAX_LINES])
            lines.append("```")
            remaining = len(diff_lines) - _REPAIR_HISTORY_DIFF_MAX_LINES
            lines.append(f"... ({remaining} more lines)")
        else:
            lines.extend(diff_lines)
            lines.append("```")
    return "\n".join(lines)


def _repair_diff(worktree_path: str, pre_head: str) -> str:
    """Return ``git diff <pre_head> HEAD`` for the worktree, or empty on failure."""
    if not worktree_path or pre_head == _WORKTREE_HEAD_UNREADABLE:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", worktree_path, "diff", pre_head, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _merge_findings(earlier: str, current: str) -> str:
    """Merge prior and current review finding lines, preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for line in (*earlier.splitlines(), *current.splitlines()):
        if not line.strip():
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return "\n".join(out)


def _diff_line_changes(
    diff: str,
) -> tuple[Counter[tuple[str, str]], Counter[tuple[str, str]]]:
    """Parse a unified diff into added and removed line multisets keyed by (path, content)."""
    added: Counter[tuple[str, str]] = Counter()
    removed: Counter[tuple[str, str]] = Counter()
    if not diff:
        return added, removed

    current_path = ""
    last_a_path = ""
    in_hunk = False

    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            in_hunk = False
            continue
        if raw.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            if raw.startswith("--- "):
                path = raw[4:].strip()
                if path.startswith("a/"):
                    last_a_path = path[2:]
                elif path == "/dev/null":
                    last_a_path = ""
                else:
                    last_a_path = path.removeprefix("a/")
                continue
            if raw.startswith("+++ "):
                path = raw[4:].strip()
                if path == "/dev/null":
                    current_path = last_a_path
                elif path.startswith("b/"):
                    current_path = path[2:]
                else:
                    current_path = path.removeprefix("b/")
                continue
            continue
        if not current_path:
            continue
        if raw.startswith("+"):
            added[(current_path, raw[1:])] += 1
        elif raw.startswith("-"):
            removed[(current_path, raw[1:])] += 1

    return added, removed


def _reverted_repair_round(
    diff: str,
    earlier_diffs: tuple[str, ...],
) -> int | None:
    """Return 1-based index of an earlier repair fully undone by diff, or None."""
    add_c, rem_c = _diff_line_changes(diff)
    for idx, earlier in enumerate(earlier_diffs, start=1):
        add_k, rem_k = _diff_line_changes(earlier)
        if not add_k and not rem_k:
            continue
        if add_k and not all(rem_c[k] >= v for k, v in add_k.items()):
            continue
        if rem_k and not all(add_c[k] >= v for k, v in rem_k.items()):
            continue
        return idx
    return None


def _fingerprints_oscillate(
    current: frozenset[tuple[str, str, str]],
    *,
    earlier: tuple[frozenset[tuple[str, str, str]], ...],
    prev: frozenset[tuple[str, str, str]] | None,
) -> bool:
    if not current:
        return False
    history: tuple[frozenset[tuple[str, str, str]], ...] = earlier
    if prev is not None:
        history = (*earlier, prev)
    return any(s and s.issubset(current) for s in history)


def _raise_oscillation_andon(
    *,
    workflow: str,
    issue_num: int,
    step_id: str,
    eval_context: dict[str, str],
    blocking: list,
    summary: str,
    repairs: int,
    no_progress: int,
) -> None:
    options = _build_andon_options(
        blocking, step_id, worktree_path=_andon_worktree(eval_context)
    )
    current_rule_ids = frozenset(v.rule_id for v in blocking)
    full_andon = AndonRecord(
        id=f"{workflow}:{issue_num}:{step_id}:0",
        kind="decision",
        issue=issue_num,
        step=step_id,
        summary=summary,
        options=options,
        rule_id="repair.oscillation",
        facts=_make_andon_facts(
            step_id=step_id,
            context=eval_context,
            trigger="repair_oscillation",
            rule_ids=current_rule_ids,
            extra={"repairs": repairs, "no_progress": no_progress},
        ),
    )
    _raise_andon(get_forge(), full_andon)


def _worktree_head(worktree_path: str) -> str:
    """Return ``git rev-parse HEAD`` for worktree_path, or an unreadable sentinel."""
    try:
        proc = subprocess.run(
            ["git", "-C", worktree_path, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return _WORKTREE_HEAD_UNREADABLE
    if proc.returncode != 0:
        return _WORKTREE_HEAD_UNREADABLE
    head = (proc.stdout or "").strip()
    return head if head else _WORKTREE_HEAD_UNREADABLE


def _heads_differ(initial: str, current: str) -> bool:
    if initial == _WORKTREE_HEAD_UNREADABLE or current == _WORKTREE_HEAD_UNREADABLE:
        return True
    return initial != current


def _merge_gate_ids(
    requires: tuple[str, ...], extra: tuple[str, ...],
) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for gate_id in (*requires, *extra):
        if gate_id not in seen:
            seen.add(gate_id)
            out.append(gate_id)
    return tuple(out)


def _gates_passed_this_eval(result, gates: dict[str, object]) -> frozenset[str]:
    """Gate ids that did not contribute a blocking violation in this evaluation."""
    blocking_sources = {
        _violation_source_gate(v, result, gates)
        for v in result.blocking
    }
    blocking_sources.discard(None)
    return frozenset(set(gates.keys()) - blocking_sources)


def _resolve_requires_gate_ids(
    step_cfg: StepConfig,
    context: dict[str, str],
    *,
    origin: Literal["requires", "accepts"],
    initial_head: str | None,
    passed_gate_ids: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], str | None, bool]:
    """Gate ids for this evaluation, captured initial HEAD, and whether recheck is included."""
    if origin == "accepts":
        return step_cfg.accepts, initial_head, False

    captured = initial_head
    wt = context.get("worktree_path", "")
    if step_cfg.recheck and wt:
        if captured is None:
            captured = _worktree_head(wt)
        current = _worktree_head(wt)
        if _heads_differ(captured, current):
            recheck_set = set(step_cfg.recheck)
            remaining_requires = tuple(
                g for g in step_cfg.requires
                if g not in passed_gate_ids or g in recheck_set or g == "review"
            )
            merged = _merge_gate_ids(remaining_requires, step_cfg.recheck)
            included_recheck = bool(step_cfg.recheck)
            return merged, captured, included_recheck
    return step_cfg.requires, captured, False


# Public aliases for requires-loop helpers (shared with redo_check / develop hooks).
MAX_AUTO_FIX_ROUNDS = _MAX_AUTO_FIX_ROUNDS
WAIVABLE_AT_AUTO_FIX_LIMIT = _WAIVABLE_AT_AUTO_FIX_LIMIT
make_andon_facts = _make_andon_facts
workflow_name = _workflow_name
build_andon_options = _build_andon_options
build_requires_gates = _build_requires_gates
fetch_fresh_issue_body = _fetch_fresh_issue_body
get_issue_labels = _get_issue_labels
get_preexisting_rule_ids = _get_preexisting_rule_ids
is_violation_repairable = _is_violation_repairable
merge_derived_allow_paths = _merge_derived_allow_paths
resolve_requires_gate_ids = _resolve_requires_gate_ids
violation_fingerprint = _violation_fingerprint
violation_source_gate = _violation_source_gate
record_requires_metrics = _safe_record_metrics
collect_flaky_test_cases = _collect_flaky_test_cases
record_flaky_from_gates = _record_flaky_from_gates
emit_preexisting_failure_blocks = _emit_preexisting_failure_blocks
record_review_reverts = _record_review_reverts
fingerprints_oscillate = _fingerprints_oscillate
merge_findings = _merge_findings


def _maybe_rerun_after_head_move(
    step_cfg: StepConfig,
    step_id: str,
    context: dict[str, str],
    *,
    origin: Literal["requires", "accepts"],
    initial_head: str | None,
    included_recheck: bool,
    repair_count: int,
    auto_fix_round: int,
    _total_repair_count: int | None,
    _initial_blocking_count: int | None,
    _passed_gate_ids: frozenset[str],
) -> int | bool | None:
    """Re-run requires with recheck when HEAD moved mid-pass without recheck in the set."""
    if origin != "requires" or not step_cfg.recheck or not context.get("worktree_path"):
        return False
    if included_recheck or initial_head is None:
        return False
    current = _worktree_head(context["worktree_path"])
    if not _heads_differ(initial_head, current):
        return False
    return run_requires_loop(
        step_cfg,
        step_id,
        context,
        repair_count=repair_count,
        auto_fix_round=auto_fix_round,
        _total_repair_count=_total_repair_count,
        _initial_blocking_count=_initial_blocking_count,
        _initial_head=initial_head,
        _passed_gate_ids=_passed_gate_ids,
        origin=origin,
    )


def _repair_limit_summary(
    step_id: str,
    *,
    repairs: int,
    no_progress: int,
    blocking_messages: list[str],
) -> str:
    base = (
        f"requires evaluation failed after {no_progress} repair(s)"
        f" in step {step_id}: "
        + "; ".join(blocking_messages)
    )
    return f"{base} repairs={repairs} no_progress={no_progress}"


def run_requires_loop(
    step_cfg: StepConfig,
    step_id: str,
    context: dict[str, str],
    *,
    repair_count: int = 0,
    auto_fix_round: int = 0,
    _prev_blocking_fingerprints: frozenset[tuple[str, str, str]] | None = None,
    _earlier_blocking_fingerprints: tuple[
        frozenset[tuple[str, str, str]], ...
    ] = (),
    _earlier_repair_diffs: tuple[str, ...] = (),
    _total_repair_count: int | None = None,
    _initial_blocking_count: int | None = None,
    _initial_head: str | None = None,
    _passed_gate_ids: frozenset[str] = frozenset(),
    origin: Literal["requires", "accepts"] = "requires",
) -> int | None:
    """Evaluate requires gates; auto-fix, repair, or raise andon as needed.

    Returns None when all gates pass, or an exit code to stop.
    Rebuilds gates and fetches fresh issue body on each evaluation.
    May raise RetrySignal — callers must propagate it (not counted as repair).
    """
    from issuesmith.gates.base import ContractInput
    from issuesmith.repair import apply_auto_fixes, evaluate_requires

    if _total_repair_count is None:
        _total_repair_count = repair_count

    gate_ids, _initial_head, _included_recheck = _resolve_requires_gate_ids(
        step_cfg,
        context,
        origin=origin,
        initial_head=_initial_head,
        passed_gate_ids=_passed_gate_ids,
    )
    if not gate_ids:
        return None

    # Always fetch fresh issue body (not from context cache)
    body = _fetch_fresh_issue_body(context)

    # Rebuild allow_paths from fresh body (fall back to context value)
    fresh_allow_paths: str | None = None
    if body:
        try:
            from issuesmith.context_hook import parse_issue_metadata
            metadata = parse_issue_metadata(body)
            ap_raw = metadata.get("allow_paths", [])
            if isinstance(ap_raw, list) and ap_raw:
                fresh_allow_paths = "\n".join(f"- {p}" for p in ap_raw)
        except Exception as exc:
            logger.warning(
                "requires step=%s: fresh allow_paths parse failed, using context value: %s",
                step_id,
                exc,
            )
            pass

    eval_context = dict(context)
    if fresh_allow_paths is not None:
        eval_context["allow_paths"] = fresh_allow_paths

    from issuesmith.gates import GateBuildError
    try:
        gates = _build_requires_gates(gate_ids, eval_context, step_id)
    except GateBuildError as exc:
        summary = f"gate could not be built in step {step_id}: {exc}"
        full_andon = AndonRecord(
            id=f"{_workflow_name(eval_context)}:{eval_context.get('issue_number', 0)}:{step_id}:0",
            kind="broken",
            issue=int(eval_context.get("issue_number") or "0"),
            step=step_id,
            summary=summary,
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="gate_error",
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    labels = _get_issue_labels(context)
    inp = ContractInput(body=body, labels=labels)

    preexisting_ids = _get_preexisting_rule_ids(step_cfg, eval_context, gates)
    result = evaluate_requires(
        gates, body, labels, preexisting_rule_ids=preexisting_ids
    )
    # Shared with recursive calls and engine._run_guarded_with_requires (#3756).
    flaky_cases = _collect_flaky_test_cases(gates)
    if flaky_cases:
        _record_flaky_from_gates(flaky_cases, eval_context, step_id)
    _emit_preexisting_failure_blocks(gates, eval_context)
    _merge_derived_allow_paths(context, gates)

    issue_num = int(eval_context.get("issue_number") or "0")
    _record_review_reverts(gates, step_id, issue_num)
    workflow = _workflow_name(eval_context)

    # Gate exception → andon(broken), no repair attempted.
    if result.gate_error is not None:
        gate_exc = result.gate_error
        summary = (
            f"requires gate raised exception in step {step_id}: "
            f"{result.gate_error_id}: {type(gate_exc).__name__}: {gate_exc}"
        )
        tb = gate_exc.__traceback__
        if tb is None:
            evidence = ""
        else:
            evidence = "".join(
                traceback.format_list(traceback.extract_tb(tb)[-3:])
            )
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="broken",
            issue=issue_num,
            step=step_id,
            summary=summary,
            evidence=evidence,
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="gate_error",
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    # Preexisting violations: visualize only, do not block.
    if result.preexisting:
        _record_preexisting_violations(result.preexisting, step_id, eval_context, issue_num)

    _passed_gate_ids = _passed_gate_ids | _gates_passed_this_eval(result, gates)

    if not result.blocking:
        print(
            _format_pass_summary(step_id, gates, [*result.blocking, *result.preexisting]),
            file=sys.stderr,
        )
        _safe_record_metrics("requires_check", step_id, issue_num, origin=origin)
        rerun = _maybe_rerun_after_head_move(
            step_cfg,
            step_id,
            context,
            origin=origin,
            initial_head=_initial_head,
            included_recheck=_included_recheck,
            repair_count=repair_count,
            auto_fix_round=auto_fix_round,
            _total_repair_count=_total_repair_count,
            _initial_blocking_count=_initial_blocking_count,
            _passed_gate_ids=_passed_gate_ids,
        )
        if rerun is not False:
            return rerun
        return None

    # Try deterministic auto-fixes for auto_fixable violations.
    # Bounded: every round re-evaluates all gates (full pytest included). Only
    # rule_ids in _WAIVABLE_AT_AUTO_FIX_LIMIT may be waived at the cap (base is
    # rebased at P3). Other auto-fixable violations at the cap go to repair.
    has_auto_fixable = any(v.auto_fixable for v in result.blocking)
    if has_auto_fixable and auto_fix_round >= _MAX_AUTO_FIX_ROUNDS:
        waived = [
            v
            for v in result.blocking
            if v.auto_fixable and v.rule_id in _WAIVABLE_AT_AUTO_FIX_LIMIT
        ]
        if waived:
            print(
                f"[issuesmith-dispatch] auto-fix round limit ({_MAX_AUTO_FIX_ROUNDS}) reached in step {step_id}; "
                "waiving: " + ", ".join(v.rule_id for v in waived)
            )
            _safe_record_metrics(
                "requires_waived",
                step_id,
                issue_num,
                rule_ids=[v.rule_id for v in waived],
                origin=origin,
                violations=waived,
            )
        demoted = [
            replace(v, auto_fixable=False, fix_hint=None)
            for v in result.blocking
            if v.auto_fixable and v.rule_id not in _WAIVABLE_AT_AUTO_FIX_LIMIT
        ]
        kept = [v for v in result.blocking if not v.auto_fixable]
        result = replace(result, blocking=[*kept, *demoted])
    elif has_auto_fixable:
        result, inp = apply_auto_fixes(result, gates, inp)
        # A base catch-up moves HEAD: the remaining violations are stale.
        caught_up = any(r.startswith("base_freshness.") for r in result.auto_fixed)
        if not result.blocking or caught_up:
            return run_requires_loop(
                step_cfg, step_id, context,
                repair_count=repair_count,
                auto_fix_round=auto_fix_round + 1,
                _total_repair_count=_total_repair_count,
                _initial_blocking_count=_initial_blocking_count,
                _initial_head=_initial_head,
                _passed_gate_ids=_passed_gate_ids,
                origin=origin,
            )

    if not result.blocking:
        print(
            _format_pass_summary(step_id, gates, [*result.blocking, *result.preexisting]),
            file=sys.stderr,
        )
        _safe_record_metrics("requires_check", step_id, issue_num, origin=origin)
        rerun = _maybe_rerun_after_head_move(
            step_cfg,
            step_id,
            context,
            origin=origin,
            initial_head=_initial_head,
            included_recheck=_included_recheck,
            repair_count=repair_count,
            auto_fix_round=auto_fix_round,
            _total_repair_count=_total_repair_count,
            _initial_blocking_count=_initial_blocking_count,
            _passed_gate_ids=_passed_gate_ids,
        )
        if rerun is not False:
            return rerun
        return None

    unmerged = [v for v in result.blocking if v.rule_id == "deps.unmerged"]
    if unmerged:
        entry_phase = _deps_entry_phase(step_id)
        if entry_phase is not None and issue_num:
            return _park_run_for_deps(
                step_id, entry_phase, issue_num, unmerged, origin=origin
            )
        if _deps_gated_by_admission(step_id):
            for v in unmerged:
                print(
                    f"[requires] {step_id} deps.unmerged deferred to phase admission "
                    f"(deps_terminal): {v.message}",
                    file=sys.stderr,
                )
            _safe_record_metrics(
                "requires_deps_deferred", step_id, issue_num, origin=origin
            )
            result = replace(
                result,
                blocking=[v for v in result.blocking if v.rule_id != "deps.unmerged"],
            )
        if not result.blocking:
            print(
                _format_pass_summary(
                    step_id, gates, [*result.blocking, *result.preexisting]
                ),
                file=sys.stderr,
            )
            _safe_record_metrics("requires_check", step_id, issue_num, origin=origin)
            rerun = _maybe_rerun_after_head_move(
                step_cfg,
                step_id,
                context,
                origin=origin,
                initial_head=_initial_head,
                included_recheck=_included_recheck,
                repair_count=repair_count,
                auto_fix_round=auto_fix_round,
                _total_repair_count=_total_repair_count,
                _initial_blocking_count=_initial_blocking_count,
                _passed_gate_ids=_passed_gate_ids,
            )
            if rerun is not False:
                return rerun
            return None

    from issuesmith.gates import ENVIRONMENT_RULE_IDS

    env_violation = next(
        (v for v in result.blocking if v.rule_id in ENVIRONMENT_RULE_IDS),
        None,
    )
    if env_violation is not None:
        rule_id = env_violation.rule_id
        full_andon = AndonRecord(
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
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="non_repairable",
                rule_ids=[rule_id],
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    from issuesmith.gates import BASE_CATCH_UP_RULE_IDS

    catch_up_violation = next(
        (v for v in result.blocking if v.rule_id in BASE_CATCH_UP_RULE_IDS),
        None,
    )
    if catch_up_violation is not None:
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=(
                f"base catch-up failed in step {step_id}: "
                f"{catch_up_violation.message}"
            ),
            rule_id=catch_up_violation.rule_id,
            options=_build_andon_options(
                result.blocking, step_id, worktree_path=_andon_worktree(eval_context)
            ),
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="non_repairable",
                rule_ids=[v.rule_id for v in result.blocking],
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    current_fingerprints = frozenset(_violation_fingerprint(v) for v in result.blocking)
    current_rule_ids = frozenset(v.rule_id for v in result.blocking)
    if _initial_blocking_count is None:
        _initial_blocking_count = len(current_fingerprints)

    from issuesmith.ops.redo_check import judge_progress

    progress = judge_progress(
        _prev_blocking_fingerprints,
        current_fingerprints,
        repair_count,
        step_cfg.repair.max,
    )
    no_progress_count = progress.no_progress

    if _fingerprints_oscillate(
        current_fingerprints,
        earlier=_earlier_blocking_fingerprints,
        prev=_prev_blocking_fingerprints,
    ):
        summary = (
            f"repair oscillation detected in step {step_id} "
            f"after {_total_repair_count} repair(s): "
            + "; ".join(sorted(current_rule_ids))
        )
        _raise_oscillation_andon(
            workflow=workflow,
            issue_num=issue_num,
            step_id=step_id,
            eval_context=eval_context,
            blocking=result.blocking,
            summary=summary,
            repairs=_total_repair_count,
            no_progress=no_progress_count,
        )
        return 1

    # Non-repairable violations → andon(decision) without repair
    non_repairable = [
        v for v in result.blocking
        if not _is_violation_repairable(
            v.rule_id,
            gates,
            step_id,
            gate_id=_violation_source_gate(v, result, gates),
        )
    ]
    if non_repairable:
        resume_step: str | None = None
        issue_gate_rule_ids: set[str] = set()
        for v in non_repairable:
            src = _violation_source_gate(v, result, gates)
            if src is None:
                continue
            try:
                from issuesmith.gates import resolve_gate

                if resolve_gate(src).input_kind == "issue":
                    issue_gate_rule_ids.add(v.rule_id)
                    if resume_step is None:
                        resume_step = _design_step_id()
            except Exception as exc:
                logger.warning(
                    "requires step=%s: resolve_gate(%s) failed, violation %s not classified: %s",
                    step_id,
                    src,
                    v.rule_id,
                    exc,
                )
                continue
        options = _build_andon_options(
            result.blocking,
            step_id,
            resume_step=resume_step,
            worktree_path=_andon_worktree(eval_context),
        )
        summary = (
            f"non-repairable gate violation in step {step_id}: "
            + "; ".join(v.message for v in non_repairable)
        )
        blocking_ids = [v.rule_id for v in result.blocking]
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="non_repairable",
                rule_ids=blocking_ids,
                extra={
                    "issue_gate_rule_ids": _rule_ids_sorted(issue_gate_rule_ids) or None,
                },
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    blocking_messages = [v.message for v in result.blocking]

    if progress.outcome == "limit":
        options = _build_andon_options(
            result.blocking, step_id, worktree_path=_andon_worktree(eval_context)
        )
        summary = _repair_limit_summary(
            step_id,
            repairs=_total_repair_count,
            no_progress=no_progress_count,
            blocking_messages=blocking_messages,
        )
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="repair_limit",
                rule_ids=current_rule_ids,
                extra={"repairs": _total_repair_count, "no_progress": no_progress_count},
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    safety_limit = step_cfg.repair.max + _initial_blocking_count
    if _total_repair_count >= safety_limit:
        options = _build_andon_options(
            result.blocking, step_id, worktree_path=_andon_worktree(eval_context)
        )
        summary = _repair_limit_summary(
            step_id,
            repairs=_total_repair_count,
            no_progress=no_progress_count,
            blocking_messages=blocking_messages,
        )
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=_make_andon_facts(
                step_id=step_id,
                context=eval_context,
                trigger="repair_limit",
                rule_ids=current_rule_ids,
                extra={"repairs": _total_repair_count, "no_progress": no_progress_count},
            ),
        )
        _raise_andon(get_forge(), full_andon)
        return 1

    blocking_rule_ids = list(dict.fromkeys(v.rule_id for v in result.blocking))
    _safe_record_metrics(
        "requires_repair",
        step_id,
        issue_num,
        rule_ids=blocking_rule_ids,
        origin=origin,
        violations=result.blocking,
    )

    # Launch repair step — may raise RetrySignal (not counted as repair).
    worktree_path = (eval_context.get("worktree_path") or "").strip()
    pre_repair_head = _worktree_head(worktree_path) if worktree_path else ""
    repair_context = dict(context)
    if fresh_allow_paths is not None:
        repair_context["allow_paths"] = fresh_allow_paths
    rc = _run_repair_step(result.blocking, step_id, repair_context)
    if rc is not None:
        return rc  # repair step failed

    from issuesmith.gates.review import previous_findings

    next_context = {
        **context,
        "previous_findings": _merge_findings(
            context.get("previous_findings", ""),
            previous_findings(result.blocking, step_id),
        ),
    }
    diff = _repair_diff(worktree_path, pre_repair_head) if worktree_path else ""
    if worktree_path:
        next_context["repair_diff"] = diff
    prior_history = context.get("repair_history", "")
    entry = _repair_history_entry(_total_repair_count + 1, result.blocking, diff)
    if prior_history:
        next_context["repair_history"] = f"{prior_history}\n\n{entry}"
    else:
        next_context["repair_history"] = entry

    reverted_k = _reverted_repair_round(diff, _earlier_repair_diffs)
    if reverted_k is not None:
        summary = (
            f"repair {_total_repair_count + 1} reverted repair {reverted_k} "
            f"in step {step_id}: "
            + "; ".join(sorted(current_rule_ids))
        )
        _raise_oscillation_andon(
            workflow=workflow,
            issue_num=issue_num,
            step_id=step_id,
            eval_context=eval_context,
            blocking=result.blocking,
            summary=summary,
            repairs=_total_repair_count + 1,
            no_progress=no_progress_count,
        )
        return 1

    new_earlier_fps: tuple[frozenset[tuple[str, str, str]], ...] = (
        _earlier_blocking_fingerprints
    )
    if _prev_blocking_fingerprints is not None:
        new_earlier_fps = (
            *_earlier_blocking_fingerprints,
            _prev_blocking_fingerprints,
        )

    return run_requires_loop(
        step_cfg, step_id, next_context,
        repair_count=no_progress_count,
        _prev_blocking_fingerprints=current_fingerprints,
        _earlier_blocking_fingerprints=new_earlier_fps,
        _earlier_repair_diffs=(*_earlier_repair_diffs, diff),
        _total_repair_count=_total_repair_count + 1,
        _initial_blocking_count=_initial_blocking_count,
        _initial_head=_initial_head,
        _passed_gate_ids=_passed_gate_ids,
        origin=origin,
    )


def _record_preexisting_violations(
    violations: list,
    step_id: str,
    context: dict[str, str],
    issue_num: int,
) -> None:
    """Post preexisting violations to issue comment and record metrics."""
    _safe_record_metrics("requires_preexisting", step_id, issue_num)
    if not issue_num:
        return
    try:
        msg = (
            "## requires: preexisting violations (non-blocking)\n\n"
            + "\n".join(f"- `{v.rule_id}`: {v.message}" for v in violations)
        )
        get_forge().issue_comment(issue_num, msg)
    except Exception as exc:
        logger.warning(
            "preexisting violations comment not posted step=%s issue=#%s: %s",
            step_id,
            issue_num,
            exc,
        )
        pass


record_preexisting_violations = _record_preexisting_violations

_WAIT_SLOT_CAUSES = frozenset({"route_empty", "paused", "draining", "engine_limit"})


def _handle_retry_signal(
    sig: RetrySignal,
    step_id: str,
    issue_number: int | None,
    *,
    task_uuid: str | None = None,
) -> None:
    """Hand the running task back to ghdag as a quota wait.

    1. Project the waiting marker onto the Issue.
    2. Emit ``PIPELINE_STATUS: WAIT_QUOTA`` plus the ``WAIT_QUOTA: after=<iso> engines=<a,b>``
       companion line. ghdag >= 0.106.0 pauses those engines until ``after``, deletes the
       attempt result and leaves the task pending (no ``done/`` marker), so downstream depends
       do not start and no failure hook / circuit breaker fires.
    """
    from issuesmith.engine import ROLE_ENGINES

    uuid = (task_uuid if task_uuid is not None else env_vars.task_uuid()).strip()
    role = getattr(sig, "role", "") or ""
    cause = getattr(sig, "cause", "") or ""
    if issue_number:
        # Imported here: ops.labels reads config at import time.
        from issuesmith.ops.labels import add_attention

        add_attention(get_forge(), issue_number, waiting=True)
    if cause in _WAIT_SLOT_CAUSES and sig.engines:
        engines = sorted(set(sig.engines))
        wait_kind = "slot"
        after_display = "-"
        print(
            f"[issuesmith-dispatch] waiting step={step_id} uuid={uuid or '-'} "
            f"reason={sig.reason.value} cause={cause or '-'} wait={wait_kind} "
            f"after={after_display} role={role or '-'} engines={engines}",
            file=sys.stderr,
        )
        write_reply_block(
            outcome="wait_slot",
            engines=engines,
            reason=cause,
        )
        return
    engines = _wait_quota_engines(role, ROLE_ENGINES, sig.engines)
    after = _wait_quota_after(sig.after)
    wait_kind = "quota"
    reply_reason = cause or sig.reason.value
    print(
        f"[issuesmith-dispatch] waiting step={step_id} uuid={uuid or '-'} "
        f"reason={sig.reason.value} cause={cause or '-'} wait={wait_kind} "
        f"after={after or '-'} role={role or '-'} engines={engines}",
        file=sys.stderr,
    )
    write_reply_block(
        outcome="wait_quota",
        engines=engines,
        after=after or None,
        reason=reply_reason,
    )


def _wait_quota_engines(
    role: str,
    role_engines: Mapping[str, Collection[str]],
    engines: Collection[str] = (),
) -> list[str]:
    """Engines to pause: explicit list, else the role's engines, else all configured.

    ghdag rejects an empty engine list as ``WAIT_QUOTA_INVALID``.
    """
    if engines:
        return sorted(engines)
    if role and role_engines.get(role):
        return sorted(role_engines[role])
    return sorted({engine for engines in role_engines.values() for engine in engines})


def _wait_quota_after(after: datetime | None) -> str:
    """ISO-8601 ``after`` for the companion line; naive datetimes are taken as UTC."""
    if after is None:
        return ""
    if after.tzinfo is None or after.tzinfo.utcoffset(after) is None:
        after = after.replace(tzinfo=timezone.utc)
    return after.isoformat()


def handle_retry_signal(
    sig: "RetrySignal",
    step_id: str,
    issue_number: "int | None",
    *,
    task_uuid: "str | None" = None,
) -> None:
    """Public wrapper for :func:`_handle_retry_signal` (stable import path for hosts)."""
    _handle_retry_signal(sig, step_id, issue_number, task_uuid=task_uuid)


def main(argv: list[str]) -> int:
    from issuesmith.config import ConfigError  # noqa: PLC0415
    from issuesmith.gates import validate_step_requires  # noqa: PLC0415

    try:
        validate_step_requires(get_config().steps)
    except ConfigError as exc:
        return fail(exc.code, exc.message, exc.hint)
    if not argv:
        return fail(
            "MISSING_ARGUMENT",
            "dispatch: step id required",
            "usage: issuesmith dispatch <step_id> [key=value ...]",
        )

    step_id, raw_context = argv[0], argv[1:]
    try:
        context = expand_context_file(parse_context(raw_context))
    except ValueError as exc:
        return fail(
            "INVALID_VALUE",
            str(exc),
            "check dispatch context key=value pairs and the context_file passed on the command line",
        )

    raw_issue = (context.get("issue_number") or "").strip()
    if not raw_issue:
        return fail(
            "MISSING_ARGUMENT",
            "dispatch: issue_number is required",
            "pass issue_number=<N>, e.g. issuesmith dispatch <step> issue_number=123",
        )
    if not (raw_issue.isascii() and raw_issue.isdecimal() and int(raw_issue) > 0):
        return fail(
            "INVALID_VALUE",
            f"dispatch: issue_number must be a positive integer, got {raw_issue!r}",
            "pass the Issue number as digits, e.g. issue_number=123",
        )
    issue_number = int(raw_issue)

    from issuesmith.metrics_events import record_step_started

    record_step_started(get_config().paths, step=step_id, issue=issue_number)

    _refresh_allow_paths(context)

    steps = get_config().steps
    step_entry = steps.get(step_id)
    if step_entry is not None and step_entry.check_of and not step_entry.module:
        from issuesmith.ops.redo_check import run_check

        return run_check(step_id, step_entry, context)

    try:
        maker_rc = _maybe_redo_maker_repair(step_id, context)
    except RetrySignal as sig:
        _handle_retry_signal(sig, step_id, issue_number)
        return 0
    if maker_rc is not None:
        return maker_rc

    # Module-less step (LLM-only step) guard: must be run via engine run-guarded --requires-step.
    if step_id in steps and not steps[step_id].module:
        summary = (
            f"step {step_id} has no module; run it via engine run-guarded "
            f"--requires-step {step_id}"
        )
        broken = StepResult(status="andon", andon=Andon(kind="broken", rule_id="step.no_module", summary=summary))
        return map_step_result(broken, step_id=step_id, context=context)

    # Repair recursion guard: if ISSUESMITH_REPAIR_ACTIVE is set and we are asked to
    # run the repair step again, stop immediately with andon(broken).
    if step_id == REPAIR_STEP_ID and env_vars.repair_active():
        summary = "repair step re-entered itself (ISSUESMITH_REPAIR_ACTIVE is set)"
        broken = StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="step.repair_reentered", summary=summary),
        )
        return map_step_result(broken, step_id=step_id, context=context)

    try:
        rc = _try_python_step(step_id, context)
        if rc is not None:
            return rc

        try:
            return _run_bash_step(step_id, context)
        except (KeyError, FileNotFoundError) as exc:
            fail(
                "FAILED",
                str(exc),
                "add the step to issuesmith.yaml or provide its template under workflows/",
            )
            if step_id not in get_config().steps:
                template_path = _setting("TEMPLATE_DIR") / f"{step_id}.md"
                summary = (
                    f"step {step_id} is not in config.steps and "
                    f"template {template_path} was not found"
                )
            else:
                summary = str(exc)
            broken = StepResult(status="andon", andon=Andon(kind="broken", rule_id="step.not_found", summary=summary))
            return map_step_result(broken, step_id=step_id, context=context)
    except RetrySignal as sig:
        _handle_retry_signal(sig, step_id, issue_number)
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
