"""ghdag runner hooks for the reference develop line (failure record on the Issue)."""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ghdag.dag import AuditHooks

from issuesmith.config import IssuesmithConfig, PhaseConfig, get_config
from issuesmith.forge import get_forge
from issuesmith.observe.jsonl import parse_exec_key
from issuesmith.task_failure import COMMENT_MARKER, format_record, redact_secrets

if TYPE_CHECKING:
    from ghdag.dag import Task
    from ghdag.metrics import TaskMetrics

logger = logging.getLogger(__name__)

_FENCE = "`" * 3
_STDERR_TAIL_CHARS = 1500
_STDERR_TAIL_LINES = 30
_RECOVERY_TIMEOUT = (
    "RECOVERY: the step hit the task time limit; split the work or reuse the "
    "existing worktree branch before re-running"
)
_RECOVERY_INTERACTIVE = (
    "RECOVERY: the engine stopped on a question; fix the non-interactive "
    "constraints in the order before re-running, and do not switch engines"
)


def parse_line_key(key: object, namespaces: Collection[str]) -> tuple[str, int] | None:
    """``<workflow>:<handler>:<issue>[:<generation>]`` -> (handler, issue)."""
    parsed = parse_exec_key(key)
    if parsed is None or parsed[0] not in namespaces:
        return None
    return parsed[1], parsed[2]


_REDO_REASON_TEXT = {
    "no_result_path": "no result path",
    "result_missing": "result file missing",
    "no_redo_section": "no usable redo section",
    "no_step": "no step in the redo section",
}


def _stderr_tail(text: str) -> str:
    stripped = redact_secrets((text or "").strip())
    if not stripped:
        return ""
    tail = "\n".join(stripped.splitlines()[-_STDERR_TAIL_LINES :])
    if len(tail) > _STDERR_TAIL_CHARS:
        tail = "..." + tail[-_STDERR_TAIL_CHARS :]
    return tail


def _recovery_suffix(failure_class: str | None) -> str:
    if failure_class == "TIMEOUT":
        return f"\n\n{_RECOVERY_TIMEOUT}"
    if failure_class == "INTERACTIVE_PROMPT":
        return f"\n\n{_RECOVERY_INTERACTIVE}"
    return ""


def format_failure_comment(
    *,
    issue: int,
    handler: str,
    step: str,
    task_uuid: str,
    returncode: int,
    failure_class: str | None,
    stderr_text: str,
    engine: str | None,
    stderr_path: str | None,
) -> str:
    fields = [
        f"- step: `{step}`",
        f"- task: `{task_uuid}`",
        f"- engine: `{engine or '-'}`",
        f"- exit code: `{returncode}`",
        f"- failure class: `{failure_class or '-'}`",
    ]
    if stderr_path:
        fields.append(f"- stderr path: `{stderr_path}`")
    body = f"{COMMENT_MARKER}\n## Task failed ({step})\n\n" + "\n".join(fields)
    tail = _stderr_tail(stderr_text)
    if tail:
        body += (
            f"\n\n{_FENCE}text\n"
            + tail.replace(_FENCE, "'''")
            + f"\n{_FENCE}"
        )
    body += (
        f"\n\n`python3 -m issuesmith resume {issue} --from {step} --handler {handler}`"
    )
    body += _recovery_suffix(failure_class)
    body += "\n\n" + format_record(
        task_uuid=task_uuid,
        step=step,
        returncode=returncode,
        failure_class=failure_class or "",
        stderr_tail=tail,
    )
    return body


def _then_phase(cfg: IssuesmithConfig, issue: int, phase_name: str) -> PhaseConfig | None:
    """The ``then`` phase of ``phase_name`` when the Issue is admissible to it once done."""
    try:
        then = cfg.phase(phase_name).then
    except KeyError:
        return None
    if not then:
        return None
    from issuesmith.preconditions import PreconditionContext, evaluate
    from issuesmith.queue_decision import label_names

    nxt = cfg.phase(then)
    client = get_forge()
    try:
        data = client.issue_get(issue, fields=["state", "body", "labels"])
    except Exception as exc:  # noqa: BLE001 — runner must not crash on forge errors
        logger.warning("%s", f"[develop_hooks] then: issue read failed for #{issue}: {exc}")
        return None
    if not isinstance(data, dict):
        return None
    ns = cfg.label_namespace
    labels = (label_names(data) - {f"{ns}:{phase_name}-running"}) | {f"{ns}:{phase_name}-done"}
    ctx = PreconditionContext(issue=data, labels=labels, client=client, issue_number=issue)
    try:
        ok, _why = evaluate(nxt, ctx, cfg)
    except Exception as exc:  # noqa: BLE001 — runner must not crash on forge errors
        logger.warning("%s", f"[develop_hooks] then: {then} admission failed for #{issue}: {exc}")
        return None
    return nxt if ok else None


def _failure_is_retried(cfg: IssuesmithConfig, uuid: str) -> bool:
    """True when the ghdag done marker says the engine error is non-final (ghdag reruns)."""
    try:
        text = (cfg.paths.done_dir / uuid).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return text.strip() == "ENGINE_ERROR"


def _raise_task_failed_andon(
    cfg: IssuesmithConfig,
    issue: int,
    handler: str,
    step: str,
    uuid: str,
    failure_class: str | None,
    *,
    stderr_text: str,
) -> None:
    from issuesmith.andon import AndonRecord, raise_andon
    from issuesmith.ops.dispatch import make_andon_facts, workflow_name

    context = {"issue_number": str(issue), "workflow_name": cfg.workflow_name()}
    workflow = workflow_name(context)
    extra: dict[str, str] = {}
    if failure_class is not None:
        extra["failure_class"] = failure_class
    extra["stderr_tail"] = _stderr_tail(stderr_text).replace("```", "'''")
    summary = (
        f"task failed in step {step} ({failure_class or '-'}); resume: "
        f"python3 -m issuesmith resume {issue} --from {step} --handler {handler}"
    )
    record = AndonRecord(
        id=f"{workflow}:{issue}:{step}:0",
        kind="broken",
        issue=issue,
        step=step,
        summary=summary,
        rule_id="task.failed",
        facts=make_andon_facts(
            step_id=step,
            context=context,
            trigger="task_failed",
            rule_ids={"task.failed"},
            extra=extra,
        ),
        incident=f"task:{uuid}",
    )
    raise_andon(get_forge(), record)


class DevelopLineHooks(AuditHooks):
    """Runner hooks for the reference develop line (phase records and failure comments)."""

    def __init__(self) -> None:
        super().__init__()
        self._line_configs: dict[str, IssuesmithConfig] = {}

    def _runner_config(self) -> IssuesmithConfig:
        return get_config()

    def _record_namespaces(self, runner: IssuesmithConfig) -> set[str]:
        return {runner.label_namespace, runner.workflow_name(), *runner.line_configs.keys()}

    def _comment_namespaces(self, runner: IssuesmithConfig) -> set[str]:
        namespaces = {runner.label_namespace}
        namespaces.update(wf.name for wf in runner.observe.workflows)
        return namespaces

    def _config_for_task(self, task: Task) -> IssuesmithConfig | None:
        key = task.idempotency_key
        if not isinstance(key, str):
            return None
        workflow = key.split(":", 1)[0]
        runner = self._runner_config()
        if workflow == runner.workflow_name():
            return runner
        path = runner.line_configs.get(workflow)
        if path is None:
            return None
        cached = self._line_configs.get(workflow)
        if cached is not None:
            return cached
        try:
            from issuesmith.config import load_config

            loaded = load_config(path)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on config errors
            logger.warning("%s", f"[develop_hooks] line config {workflow!r} load failed: {exc}")
            return None
        self._line_configs[workflow] = loaded
        return loaded

    def _task_fields(self, task: Task) -> tuple[IssuesmithConfig, int, str] | None:
        runner = self._runner_config()
        parsed = parse_line_key(task.idempotency_key, self._record_namespaces(runner))
        if parsed is None:
            return None
        _handler, issue = parsed
        step = str((task.annotations or {}).get("step_name") or "")
        if not step or step == "-":
            return None
        cfg = self._config_for_task(task)
        if cfg is None:
            return None
        return cfg, issue, step

    def _release_if_parked_for_deps(self, task: Task) -> bool:
        """True when the failed run was parked in waiting_deps (not a failure).

        Removes the phase's running/ready status so the labels show the wait.
        """
        fields = self._task_fields(task)
        if fields is None:
            return False
        cfg, issue_num, step = fields
        from issuesmith.projection import phase_for_step
        from issuesmith.queue_store import QueueStore

        phase = phase_for_step(step, cfg)
        if phase is None:
            return False
        snap = QueueStore().snapshot()
        if not any(e.issue == issue_num and e.phase == phase for e in snap.waiting_deps):
            return False
        from dataclasses import replace

        from issuesmith.ops.labels import project_issue

        def change(st):
            if st.phases.get(phase) not in ("running", "ready"):
                return st
            return replace(
                st, phases={k: v for k, v in st.phases.items() if k != phase}
            )

        project_issue(get_forge(), issue_num, change, config=cfg)
        return True

    def _record_preexisting_from_task_result(self, task: Task) -> None:
        from issuesmith.preexisting_failures import append_records, parse_blocks, record_path

        fields = self._task_fields(task)
        if fields is None:
            return
        _cfg, issue, step = fields
        result_path = getattr(task, "result_path", None)
        if not result_path:
            return
        path = Path(str(result_path))
        if not path.is_absolute():
            path = self._runner_config().root / path
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("%s", f"[develop_hooks] preexisting result read failed: {exc}")
            return
        reports = parse_blocks(text)
        if not reports:
            return
        out_path = record_path(self._runner_config())
        try:
            append_records(
                out_path,
                reports,
                issue=issue,
                step=step,
                recorded_at=datetime.now(timezone.utc),
            )
        except OSError as exc:
            logger.warning("%s", f"[develop_hooks] preexisting record append failed: {exc}")

    def on_task_start(self, uuid: str, task: Task) -> None:
        super().on_task_start(uuid, task)
        try:
            fields = self._task_fields(task)
            if fields is None:
                return
            cfg, issue, step = fields
            from issuesmith.ops.labels import project_issue
            from issuesmith.projection import phase_for_step

            phase = phase_for_step(step, cfg)
            open_kinds: frozenset[str] | None
            try:
                from issuesmith.andon import open_andon_kinds, trusted_andon_comments

                trust = trusted_andon_comments(get_forge(), issue)
                open_kinds = None if trust.trust_blocked else open_andon_kinds(list(trust.comments))
            except Exception as exc:  # noqa: BLE001 — fail toward a visible andon
                logger.warning(
                    "%s", f"[develop_hooks] on_task_start: could not read comments of #{issue}: {exc}"
                )
                open_kinds = None

            def change(st):
                from dataclasses import replace

                if phase is None:
                    return replace(st, waiting=False)
                phases = {**st.phases, phase: "running"}
                kinds = st.andon_kinds if open_kinds is None else st.andon_kinds & open_kinds
                return replace(st, phases=phases, andon_kinds=kinds, waiting=False)

            project_issue(get_forge(), issue, change, config=cfg)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on projection errors
            logger.warning("%s", f"[develop_hooks] on_task_start failed: {exc}")

    def on_task_success(self, uuid: str, task: Task, metrics: TaskMetrics) -> None:
        super().on_task_success(uuid, task, metrics)
        try:
            self._record_preexisting_from_task_result(task)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on record errors
            logger.warning("%s", f"[develop_hooks] preexisting success record failed: {exc}")
        try:
            fields = self._task_fields(task)
            if fields is None:
                return
            cfg, issue, step = fields
            from dataclasses import replace

            from issuesmith.ops.labels import project_issue
            from issuesmith.projection import is_final_step, phase_for_step

            if not is_final_step(step, cfg):
                return
            phase = phase_for_step(step, cfg)
            if phase is None:
                return
            nxt = _then_phase(cfg, issue, phase)
            if nxt is not None:
                try:
                    from issuesmith.queue import enqueue_then_phase
                    from issuesmith.queue_store import QueueStore

                    enqueue_then_phase(
                        QueueStore(),
                        issue=issue,
                        finished_phase=phase,
                        next_phase=nxt.name,
                        run_key=uuid,
                    )
                except Exception as exc:  # noqa: BLE001 — runner must not crash on queue errors
                    logger.warning(
                        "%s",
                        f"[develop_hooks] then: could not enqueue {nxt.name} for #{issue}: {exc}",
                    )
            project_issue(
                get_forge(),
                issue,
                lambda st: replace(st, phases={**st.phases, phase: "done"}),
                config=cfg,
            )
        except Exception as exc:  # noqa: BLE001 — runner must not crash on projection errors
            logger.warning("%s", f"[develop_hooks] on_task_success failed: {exc}")

    def on_task_failure(
        self,
        uuid: str,
        task: Task,
        returncode: int,
        stderr_text: str,
        metrics: TaskMetrics,
    ) -> None:
        super().on_task_failure(uuid, task, returncode, stderr_text, metrics)
        try:
            self._record_preexisting_from_task_result(task)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on record errors
            logger.warning("%s", f"[develop_hooks] preexisting failure record failed: {exc}")
        try:
            runner = self._runner_config()
        except Exception as exc:  # noqa: BLE001 — runner must not crash on config errors
            logger.warning("%s", f"[develop_hooks] config load failed: {exc}")
            return
        try:
            if self._release_if_parked_for_deps(task):
                return
        except Exception as exc:  # noqa: BLE001 — runner must not crash on queue errors
            logger.warning("%s", f"[develop_hooks] parked-for-deps check failed: {exc}")
        try:
            record_fields = self._task_fields(task)
            if record_fields is not None:
                cfg, issue_num, step = record_fields
                from dataclasses import replace

                from issuesmith.ops.labels import project_issue
                from issuesmith.projection import phase_for_step

                phase = phase_for_step(step, cfg)
                if phase is not None:
                    # project_issue reads the labels once; andon_kinds come from those labels.
                    def change(st):
                        if not st.andon_kinds or st.phases.get(phase) != "running":
                            return st
                        return replace(
                            st,
                            phases={k: v for k, v in st.phases.items() if k != phase},
                        )

                    project_issue(get_forge(), issue_num, change, config=cfg)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on projection errors
            logger.warning("%s", f"[develop_hooks] failure phase record failed: {exc}")
        namespaces = self._comment_namespaces(runner)
        parsed = parse_line_key(task.idempotency_key, namespaces)
        if parsed is None:
            return
        handler, issue = parsed
        step = str((task.annotations or {}).get("step_name") or "-")
        fc = metrics.failure_class
        failure_class = fc.value if fc is not None else None
        body = format_failure_comment(
            issue=issue,
            handler=handler,
            step=step,
            task_uuid=uuid,
            returncode=returncode,
            failure_class=failure_class,
            stderr_text=stderr_text,
            engine=metrics.engine,
            stderr_path=metrics.stderr_path,
        )
        try:
            get_forge().issue_comment(issue, body)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on forge errors
            logger.warning("%s", f"[develop_hooks] failure comment failed for #{issue}: {exc}")
        try:
            fields = self._task_fields(task)
            if fields is None:
                return
            cfg, issue_num, andon_step = fields
            if _failure_is_retried(cfg, uuid):
                return
            from issuesmith.queue_decision import label_names

            data = get_forge().issue_get(issue_num, fields=["labels"])
            prefix = f"{cfg.label_namespace}:andon-"
            if any(n.startswith(prefix) for n in label_names(data)):
                return
            _raise_task_failed_andon(
                cfg,
                issue_num,
                handler,
                andon_step,
                uuid,
                failure_class,
                stderr_text=stderr_text,
            )
        except Exception as exc:  # noqa: BLE001 — runner must not crash on andon errors
            logger.warning("%s", f"[develop_hooks] task failure andon failed: {exc}")

    def on_task_rejected(
        self,
        uuid: str,
        task: Task,
        retry_depth: int,
        is_final: bool,
        metrics: TaskMetrics,
    ) -> None:
        super().on_task_rejected(uuid, task, retry_depth, is_final, metrics)
        if not is_final:
            return
        try:
            self._raise_final_rejection_andon(task)
        except Exception as exc:  # noqa: BLE001 — runner must not crash on andon errors
            logger.warning("%s", f"[develop_hooks] on_task_rejected andon failed: {exc}")

    def _raise_final_rejection_andon(self, task: Task) -> None:
        try:
            runner = self._runner_config()
        except Exception as exc:  # noqa: BLE001 — runner must not crash on config errors
            logger.warning("%s", f"[develop_hooks] config load failed: {exc}")
            return
        fields = self._task_fields(task)
        if fields is None:
            return
        cfg, issue_num, task_step = fields
        from issuesmith.ops.redo_check import read_redo_section

        payload: dict | None = None
        reason = ""
        result_path = getattr(task, "result_path", None)
        if not result_path:
            reason = "no_result_path"
        else:
            path = Path(str(result_path))
            if not path.is_absolute():
                path = runner.root / path
            if not path.is_file():
                reason = "result_missing"
            else:
                try:
                    payload = read_redo_section(path)
                except (OSError, ValueError):
                    payload = None
                if payload is None:
                    reason = "no_redo_section"
                elif not str(payload.get("step") or ""):
                    reason = "no_step"
        if reason:
            self._raise_unreadable_redo_andon(cfg, runner, issue_num, task_step, reason)
            return
        assert payload is not None
        self._raise_readable_redo_andon(runner, issue_num, payload)

    def _raise_readable_redo_andon(self, runner, issue_num: int, payload: dict) -> None:
        from issuesmith.andon import AndonRecord, redesign_options
        from issuesmith.andon import raise_step_andon as raise_andon
        from issuesmith.gate_registry import Violation
        from issuesmith.ops.dispatch import (
            build_andon_options,
            make_andon_facts,
            workflow_name,
        )

        step_id = str(payload.get("step") or "")
        violations = [
            Violation(
                rule_id=str(item.get("rule_id") or ""),
                severity="fail",
                message=str(item.get("message") or ""),
                location=str(item.get("location") or "") or None,
                auto_fixable=False,
                fix_hint=None,
            )
            for item in (payload.get("violations") or [])
            if isinstance(item, dict)
        ]
        context = {
            "issue_number": str(issue_num),
            "workflow_name": runner.workflow_name(),
        }
        workflow = workflow_name(context)
        options = (
            build_andon_options(violations, step_id)
            if violations
            else [*redesign_options(step_id), "reject"]
        )
        summary = f"requires evaluation failed after redo limit in step {step_id}"
        full_andon = AndonRecord(
            id=f"{workflow}:{issue_num}:{step_id}:0",
            kind="decision",
            issue=issue_num,
            step=step_id,
            summary=summary,
            options=options,
            facts=make_andon_facts(
                step_id=step_id,
                context=context,
                trigger="repair_limit",
                rule_ids={v.rule_id for v in violations} if violations else None,
            ),
        )
        raise_andon(get_forge(), full_andon)

    def _raise_unreadable_redo_andon(
        self, cfg, runner, issue_num: int, task_step: str, reason: str
    ) -> None:
        from issuesmith.andon import AndonRecord, redesign_options
        from issuesmith.andon import raise_step_andon as raise_andon
        from issuesmith.ops.dispatch import make_andon_facts, workflow_name
        from issuesmith.queue_decision import label_names

        data = get_forge().issue_get(issue_num, fields=["labels"])
        prefix = f"{cfg.label_namespace}:andon-"
        if any(n.startswith(prefix) for n in label_names(data)):
            return
        context = {
            "issue_number": str(issue_num),
            "workflow_name": runner.workflow_name(),
        }
        workflow = workflow_name(context)
        reason_text = _REDO_REASON_TEXT.get(reason, reason)
        record = AndonRecord(
            id=f"{workflow}:{issue_num}:{task_step}:0",
            kind="decision",
            issue=issue_num,
            step=task_step,
            summary=(
                f"requires evaluation failed after redo limit in step {task_step}; "
                f"the redo result could not be read ({reason_text})"
            ),
            options=[*redesign_options(task_step), "reject"],
            facts=make_andon_facts(
                step_id=task_step,
                context=context,
                trigger="repair_limit",
                rule_ids=None,
                extra={"redo_result": reason},
            ),
        )
        raise_andon(get_forge(), record)


HOOKS_CLASS = DevelopLineHooks
