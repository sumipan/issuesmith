"""Language packs: host-facing vocabulary and GitHub-posted text.

A :class:`LanguagePack` holds two kinds of strings:

* the vocabulary issuesmith uses to read the host's Issue bodies (section
  headings, sub-design header prefix, table columns, change-kind words, ...)
* the text issuesmith posts to GitHub (Issue comments, andon summaries and
  option descriptions), keyed ``<module>.<id>`` in :attr:`LanguagePack.messages`

The package ships the English pack :data:`EN` only. A host that writes Issues in
another language points ``language_pack:`` in ``issuesmith.yaml`` at a YAML file
loaded by :func:`load_language_pack`. Logs, exception messages, CLI output and
Violation ``message`` / ``fix_hint`` stay English literals and are not part of a pack.

This module must stay import-light: it is imported by ``issuesmith.config``.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml


@dataclass(frozen=True)
class LanguagePack:
    """Vocabulary and GitHub-posted text of one host language."""

    # --- Issue body vocabulary -------------------------------------------------
    # H2 section headings, keyed by role (acceptance_criteria, design, ...).
    sections: Mapping[str, str]
    # Bold-label subsections every ``#### <sub_header_prefix>N:`` block must have:
    # (scope, design policy, changed files, acceptance criteria).
    sub_design_subsections: tuple[str, ...]
    # ``#### <prefix>N:`` marks one sub design.
    sub_header_prefix: str
    # Sub-issue plan table: (#, title, target repo, content, depends on).
    sub_plan_columns: tuple[str, ...]
    # Change table: (repository, file path, change type, description).
    change_table_columns: tuple[str, ...]
    # Depends-on cell value meaning "no dependency".
    no_deps_word: str
    # Change-type words (matched case-insensitively as substrings).
    delete_words: tuple[str, ...]
    new_words: tuple[str, ...]
    # Placeholder words that mark an unfilled cell (milestone V3).
    placeholder_words: tuple[str, ...]
    # Words that make an acceptance criterion too vague to verify.
    vague_ac_words: tuple[str, ...]
    # Phrase a child Issue body uses to name its parent ("derived from #N").
    derived_from_phrase: str
    # Label in front of the parent Issue reference in a child body.
    parent_issue_label: str
    # Header row of the dependency table SUB1 writes into a child body.
    dependencies_table_header: str
    # H2 heading of the out-of-scope section.
    out_of_scope_heading: str
    # Words in sub design text that order a sub after another sub's completion
    # (``b1_milestone_subdesign.sub_order_without_dependency``).
    order_after_words: tuple[str, ...]

    # --- GitHub-posted text ----------------------------------------------------
    # ``<module>.<id>`` -> ``str.format`` template with keyword placeholders.
    messages: Mapping[str, str]

    @property
    def sub_plan_header(self) -> str:
        """Sub-issue plan table header row built from :attr:`sub_plan_columns`."""
        return "| " + " | ".join(self.sub_plan_columns) + " |"

    def message(self, key: str, /, **kwargs: Any) -> str:
        """Render ``messages[key]`` with ``str.format(**kwargs)``."""
        return self.messages[key].format(**kwargs)


_SECTION_KEYS: tuple[str, ...] = (
    "acceptance_criteria",
    "migration",
    "migration_state_survey",
    "sub_plan",
    "design",
    "background",
    "dependencies",
    "impact_survey",
    "milestone",
    "changed_files",
)

# Fixed tuple lengths (index positions are part of the contract).
_TUPLE_LENGTHS: dict[str, int] = {
    "sub_design_subsections": 4,
    "sub_plan_columns": 5,
    "change_table_columns": 4,
}

# GitHub-posted text, one entry per call site (keys ``<module>.<id>``). Machine
# markers (HTML comments, ``PIPELINE_STATUS:`` lines, ``Refs #N``) are not part of
# a template: callers append them so hosts cannot break parsers by translating them.
_EN_MESSAGES: dict[str, str] = {
    # andon
    "andon.widen_failed": (
        "Cannot widen allow_paths: no yaml metadata block found in Issue body.\n"
        "Requested files: {files}"
    ),
    "andon.answered": "andon `{andon_id}` answered: **{action}**",
    "andon.repeated_previous": (
        "This andon came back after {action}; recommending {recommended} instead."
    ),
    "andon.repeated_no_default": (
        "This andon came back {count} time(s) in a row after {action}; "
        "no rerun is recommended. Choose an action."
    ),
    # engine
    "engine.pre_llm_gate_violation": "pre-LLM gate violation in step {step}: {messages}",
    # ops/dispatch
    "dispatch.andon_fallback": "step {step} raised andon {kind}",
    "dispatch.gate_build_failed": "gate could not be built in step {step}: {error}",
    "dispatch.gate_exception": "requires gate raised exception in step {step}: {error}",
    "dispatch.repair_oscillation": (
        "repair oscillation detected in step {step} after {count} repair(s): {rule_ids}"
    ),
    "dispatch.non_repairable": "non-repairable gate violation in step {step}: {messages}",
    "dispatch.repairs_exhausted": (
        "requires evaluation failed after {count} repair(s) in step {step}: {messages}"
    ),
    "dispatch.preexisting_violations": (
        "## requires: preexisting violations (non-blocking)\n\n{items}"
    ),
    "dispatch.preexisting_violation_item": "- `{rule_id}`: {message}",
    # flaky_tests (#8993)
    "flaky_tests.issue_title": "Remove flaky tests from {file}",
    "flaky_tests.issue_body": (
        "```yaml\n"
        "target_repo: {target_repo}\n"
        "base_branch: {base_branch}\n"
        "allow_paths:\n"
        "  - {file}\n"
        "```\n\n"
        "{marker}\n\n"
        "## {deps_heading}\n\n"
        "none\n\n"
        "## {background_heading}\n\n"
        "Flaky tests blocked issue #{source_issue} during step {source_step} "
        "at commit {source_sha} ({occurred_at}).\n\n"
        "## {design_heading}\n\n"
        "Remove the listed tests only. Do not stabilize them with retries, "
        "longer waits, or timing assertions.\n\n"
        "## {ac_heading}\n\n"
        "- [ ] Delete the flaky tests listed below from `{file}`.\n\n"
        "{test_ids}\n"
    ),
    "flaky_tests.record_comment": (
        "Additional flaky detection on issue #{source_issue} "
        "(step {source_step}, commit {source_sha}, {occurred_at}).\n\n"
        "{marker}\n\n"
        "{test_ids}\n"
    ),
    # observe/policy
    "policy.reopened_after_failure": (
        "DAG failure detected after the Issue was closed "
        "(workflow={workflow}, step={step}, uuid={uuid}, "
        "result_line={result_line}, closed_at={closed_at}, failed_at={failed_at}). "
        "Reopening because the pipeline still failed."
    ),
    "policy.reopened_guard": (
        "DAG failed again on Issue #{issue} ({workflow}/{step}, uuid={uuid}) "
        "but it was already reopened once; leaving the Issue closed."
    ),
    "policy.unstarted_task": (
        "Runnable task has no start markers for {minutes} minutes "
        "(workflow={workflow}, step={step}, uuid={uuid}, key={key})."
    ),
    "dispatch.step_no_module": (
        "step {step} has no module; run it via engine run-guarded --requires-step {step}"
    ),
    "dispatch.repair_reentered": "repair step re-entered itself (ISSUESMITH_REPAIR_ACTIVE is set)",
    # lines/develop/prepare
    "prepare.milestone_parent": (
        "This Issue has the milestone label (a split parent). "
        "The reference develop line does not run implementation on milestone parents; "
        "use the SUB phase and child Issues instead."
    ),
    "prepare.parked_for_deps": (
        "This Issue was started before its dependencies were terminal, "
        "so it is parked until they are. Open dependencies:\n{deps}"
    ),
    # lines/develop/design (#9643)
    "design.declined": "Design LLM stopped: {reason}",
    "design.reply_invalid": (
        "Design LLM ended with a reply block that cannot be read: {detail}. "
        "The design may already be saved in the Issue; resume to run the design again."
    ),
    "design.declined_no_reason": (
        "Design LLM stopped without returning a reason in the failure reply."
    ),
    "design.not_needed": "Design LLM found the Issue not needed: {reason}",
    "design.not_needed_no_reason": (
        "Design LLM found the Issue not needed but returned no reason."
    ),
    "design.premise_confirmed": (
        "A person confirmed the premise of this Issue: the work is needed. "
        "Do not stop for the premise check again; continue with the design."
    ),
    "design.verify_failed": "Design verify still failing: {report}",
    "design.process_failed": "Design order process failed: {detail}",
    # lines/develop/repair
    "repair_step.reentered": "repair step re-entered itself (ISSUESMITH_REPAIR_ACTIVE is set)",
    "repair_step.no_violations": "repair launched without violations",
    "repair_step.no_template": "repair step has no template configured",
    # observe/policy (andon summary / evidence)
    "policy.dag_terminated": "DAG {key} terminated at step {step}; running label removed",
    "policy.dag_terminated_evidence": "uuid={uuid} result={result_path}",
    "policy.issue_stall": "issue #{issue} stalled in {phase} for {minutes} minutes",
    "policy.orphan_exec": "orphan exec UUID {uuid} has no in_flight tracking",
    "policy.chain_halted": "milestone chain parent #{parent} is halted: {reason}",
    "policy.task_timeout": "task {uuid} timed out after {elapsed} minutes",
    "policy.systemic_failure": "systemic step failure: {step} {failure_class}",
    "policy.systemic_failure_evidence": "affected issues: {issues}",
    "policy.forge_unavailable": "forge API unavailable: {consecutive} consecutive errors",
    "policy.github_api_low": "GitHub API rate limit low: {remaining} remaining",
    "policy.github_api_recovered": "GitHub API rate limit recovered",
    "policy.main_red": "main is red at {sha}: {reason}",
    "policy.main_red_evidence": "failing: {failing}",
    "policy.version_skew": "version skew: {package} pinned={pinned} installed={installed}",
    # queue
    "queue.repair_limit": "{reason} (repair limit reached)",
    "queue.intake_repair": (
        "## Intake check: asked B1 to fix the Issue body\n\n{reason}\n\n"
        "The queue will re-run draft (B1) to fix the Issue body, then re-check this"
        " request after draft completes."
    ),
    "queue.deletion_refs_before_dispatch": (
        "## Gate: uncovered references to deleted files (before dispatch)\n\n{references}\n\n"
        "Dispatch stopped. Fix the Issue body; the next tick re-checks it."
    ),
    "queue.deletion_refs_lead_dispatch": "On the base at dispatch time, ",
    "queue.redispatch_ok": " ghdag generation bumped (redispatch).",
    "queue.redispatch_failed": (
        " WARNING: ghdag redispatch failed (rc={rc}); run"
        " `ghdag trigger {issue} --handler {handler} --redispatch` manually."
    ),
    "queue.dispatched": (
        "issuesmith queue dispatched `{label}` for request `{request_id}`.{note}"
    ),
    "queue.dequeued": "issuesmith queue: dequeued request {request_id}. reason: {reason}",
    # queue_decision (decision reasons posted as comments)
    "queue_decision.closed": "issue #{issue} is CLOSED",
    "queue_decision.already_present": "{label} already present",
    "queue_decision.phase_requires_label": "{phase} phase requires {label} label",
    "queue_decision.phase_excludes_label": "{phase} phase rejects issues with {label} label",
    "queue_decision.missing_yaml": "missing YAML fields: {fields}",
    "queue_decision.missing_yaml_fence": (
        "The body starts with `---`; "
        "the metadata must be a fenced ```yaml block at the top of the Issue body."
    ),
    "queue_decision.unsupported_repo": (
        "target_repo {repo} is not supported by this workflow ({namespace}); "
        "supported repos: {supported}"
    ),
    "queue_decision.phase_passed_through": (
        "issuesmith queue passed phase `{phase}` through: target_repo `{repo}` is not in"
        " phases[].repos ({repos}); added `{label}`."
    ),
    # gate_rules/scope_breadth (CP1 autofix note)
    "scope_breadth.autofix_note": (
        "## CP1: allow_paths narrowed automatically\n\n"
        "**Reason**: allow_paths exceeded the breadth gate"
        " (files={before_files}, lines={before_lines}). Narrowed deterministically from"
        " the changed-files table and the acceptance criteria `paths_must_exist`,"
        " then continued.\n\n"
        "- Before: {old}\n"
        "- After: {new} (files={after_files}, lines={after_lines})\n"
    ),
    "scope_breadth.none": "(none)",
    # gate_rules/scope_coupling
    "scope_coupling.deletion_refs_item": "{lead}the following files reference deleted `{path}`:",
    "scope_coupling.deletion_refs_footer": "Add them to `allow_paths` or `paths_must_not_exist`.",
    # gates/dep
    "dep.deletion_refs_after_merge": (
        "## Gate warning: uncovered references to deleted files"
        " (re-check after dependency #{dep} merged)\n\n{references}"
    ),
    "dep.deletion_refs_lead": "After #{dep} merged, ",
    # gates/review
    "review.passed": (
        "## Review result: PASS\n\n"
        "Step {step} passed review. The acceptance criteria are checked."
    ),
    "review.passed_rereview": (
        "## Review result: PASS (re-review)\n\n"
        "Step {step} passed re-review. Previous findings:\n{findings}"
    ),
    # scope_gate
    "scope_gate.preflight_contradiction": (
        "\n**Exceeded after passing the pre-gate = gate contradiction**: this Issue passed"
        " CP1 (`scope_breadth`) and reached P0. P0 is a safety net and should not fire"
        " here. The CP1 auto-narrowing logic may have a workflow defect.\n"
    ),
    "scope_gate.too_large": (
        "## P0 stopped: allow_paths scope is too large\n{contradiction_note}\n"
        "**Reason**: `{reason}`\n\n"
        "| Metric | Value |\n|---|---|\n"
        "| Files | {files} |\n"
        "| Lines (text) | {lines} |\n"
        "| Binary (excluded from lines) | {skipped_binary} |\n"
        "| `*.jsonl` (excluded from lines) | {skipped_jsonl} |\n\n"
        "### Files per directory (top 5)\n\n"
        "| Directory | Files |\n|---|---|\n{rows}\n\n"
        "### Split hint\n\n"
        "Split the Issue by directory (top entries above) or by feature, narrow each"
        " child Issue's `allow_paths`, then remove the scope-too-large label and add"
        " the implementation-phase ready label.\n"
    ),
    "scope_gate.no_rows": "| (none) | 0 |",
    # ops/publish (PR title / body; callers append the ``Refs`` line)
    "publish.pr_title_cross_repo": "Implement {issue_repo}#{issue}",
    "publish.pr_title": "Implement Issue #{issue}",
    "publish.pr_body": "Opened automatically by issuesmith.",
    "publish.step_failed": "Publish step failed ({status}): {detail}",
    # lines/develop/merge
    "merge.ci_rerun_passed": (
        "PR #{pr}: CI passed after rerunning the failed jobs once ({checks}). "
        "A test may be flaky."
    ),
    # milestone (parent comments and SUB1 results)
    "milestone.child_no_milestone_no_link": (
        "## Child link error: no milestone and sub-issue link failed\n\n"
        "The parent Issue has no milestone and linking child #{child} as a sub-issue also failed."
    ),
    "milestone.chain_no_children": "No child Issues were created. Check the SUB1 result.",
    "milestone.chain_validation_failed": "Child Issue validation failed.\n{items}",
    "milestone.chain_validation_item": "- #{issue}: {failures}",
    "milestone.chain_closed_without_merge": (
        "Needs review: {issues} closed without {label}. If a child was consolidated "
        "into a merged sibling, run `issuesmith milestone consolidate <child> --into "
        "<sibling>` and then `issuesmith milestone resume {parent}`."
    ),
    "milestone.consolidated_into": "Consolidated into #{sibling}.",
    "milestone.chain_all_done_closed": "All sub-issues done ({children})",
    "milestone.chain_all_terminal_closed": (
        "All sub-issues are closed.\n\n"
        "- Merged: {merged}\n"
        "- Not planned: {not_planned}"
    ),
    "milestone.chain_all_done_manual": "All sub-issues done. A human closes the parent.",
    "milestone.none_item": "- (none)",
    "milestone.no_milestone": "none (sub-issue links only)",
    "milestone.log_resolved": "Resolved plan ref: row {row} -> {target}",
    "milestone.log_unresolved_forward": "Unresolved forward ref: row {row}",
    "milestone.log_excluded_milestone": "Excluded milestone dependency ({milestone_label}): #{issue}",
    "milestone.v2_missing_path": "V2: not covered by allow_paths ({path})",
    "milestone.v3_cjk_path": "V3: CJK placeholder ({path})",
    "milestone.v4_missing_dep_section": "V4: has dependencies but no ## {dependencies} section",
    "milestone.v5_dep_self": "V5: dependency points to the parent Issue itself (#{issue})",
    "milestone.v5_dep_milestone": "V5: dependency points to a milestone Issue (#{issue})",
    "milestone.v6_dep_section_unresolved": (
        "V6: dependencies section does not carry #{issue}"
    ),
    # milestone (child Issue body written by SUB1)
    "milestone.child_from_parent_ac": "- [ ] (from parent)",
    "milestone.child_cross_repo_note": (
        "> Enqueue this child after the external repository release and the"
        " dependency updates that pin that version are merged"
    ),
    "milestone.child_dependency_row": "| {index} | #{issue} ({title}) | {state} |",
    # develop line split step
    "split.not_milestone": (
        "Split step requires the configured milestone label on the parent Issue."
    ),
    "split.plan_invalid": (
        "Split plan could not be validated:\n\n{violations}"
    ),
    "split.children_failed": (
        "Some split-plan rows could not create children:\n\n{failures}\n\n"
        "Created or reused children:\n\n{created}"
    ),
    "split.validation_failed": (
        "Post-create child validation failed:\n\n{violations}"
    ),
    "split.misconfigured": "Split step is misconfigured: {detail}",
    "split.row_skipped": "- row {row} ({title}): {reason}",
    "split.child_created": "- row {row}: #{issue} {title}",
    "split.child_reused": "- row {row}: existing #{issue} {title}",
    "split.done": "Split step finished.\n\n{created}",
}


EN = LanguagePack(
    sections=dict(
        {
            "acceptance_criteria": "Acceptance Criteria",
            "migration": "Migration Steps",
            "migration_state_survey": "Runtime State Survey",
            "sub_plan": "Sub-issue Plan",
            "design": "Design",
            "background": "Background",
            "dependencies": "Dependencies",
            "impact_survey": "Impact Survey",
            "milestone": "Milestone",
            "changed_files": "Changed Files",
        }
    ),
    sub_design_subsections=("Scope", "Design Policy", "Changed Files", "Acceptance Criteria"),
    sub_header_prefix="Sub",
    sub_plan_columns=("#", "Title", "Target repo", "Content", "Depends on"),
    change_table_columns=("Repository", "File path", "Change type", "Description"),
    no_deps_word="none",
    delete_words=("delete",),
    new_words=("new", "add"),
    placeholder_words=("TBD", "TODO", "FIXME", "XXX", "placeholder"),
    vague_ac_words=("works correctly", "properly", "without problems", "as needed"),
    derived_from_phrase="derived",
    parent_issue_label="Parent issue",
    dependencies_table_header="| # | Dependency | State |",
    out_of_scope_heading="Out of Scope",
    order_after_words=("after", "once", "depends on"),
    messages=dict(_EN_MESSAGES),
)

FIELD_NAMES: tuple[str, ...] = tuple(f.name for f in dataclasses.fields(LanguagePack))


def _config_error(msg: str) -> Exception:
    # Imported lazily: issuesmith.config imports this module.
    from issuesmith.config import ConfigError

    return ConfigError(msg)


def _as_str(where: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _config_error(f"{where} must be a non-empty string")
    return value


def _as_str_tuple(where: str, value: Any) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(x, str) and x.strip() for x in value)
    ):
        raise _config_error(f"{where} must be a non-empty list of strings")
    return tuple(value)


_RENAMED_MESSAGE_PREFIXES: Mapping[str, str] = {"queue_triage.": "queue_decision."}


def _as_str_map(where: str, value: Any, expected: tuple[str, ...]) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise _config_error(f"{where} must be a mapping of strings")
    keys = {str(k) for k in value}
    missing = sorted(set(expected) - keys)
    unknown = sorted(keys - set(expected))
    if missing or unknown:
        msg = f"{where}: missing keys {missing}, unknown keys {unknown}"
        for old, new in _RENAMED_MESSAGE_PREFIXES.items():
            renamed = [k for k in unknown if k.startswith(old)]
            if renamed:
                hints = ", ".join(f"rename {k!r} to {new + k[len(old):]!r}" for k in renamed)
                msg += f"; {old!r} keys were renamed to {new!r} ({hints})"
        raise _config_error(msg)
    return {str(k): _as_str(f"{where}.{k}", v) for k, v in value.items()}


def language_pack_from_mapping(data: Any, *, source: str = "language pack") -> LanguagePack:
    """Build a :class:`LanguagePack` from a parsed mapping, validating every field.

    Missing fields and mapping entries fall back to :data:`EN`.
    Unknown keys and invalid supplied values raise ``ConfigError``.
    """
    if not isinstance(data, Mapping):
        raise _config_error(f"{source} must be a mapping")
    defaults: dict[str, Any] = {
        key: list(value) if isinstance(value, tuple) else value
        for key, value in dataclasses.asdict(EN).items()
    }
    merged = {**defaults, **data}
    for name in ("sections", "messages"):
        if isinstance(data.get(name), Mapping):
            merged[name] = {**defaults[name], **data[name]}
    data = merged
    keys = {str(k) for k in data}
    missing = sorted(set(FIELD_NAMES) - keys)
    unknown = sorted(keys - set(FIELD_NAMES))
    if missing or unknown:
        raise _config_error(f"{source}: missing keys {missing}, unknown keys {unknown}")
    values: dict[str, Any] = {}
    for f in dataclasses.fields(LanguagePack):
        raw = data[f.name]
        where = f"{source}: {f.name}"
        if f.name == "sections":
            values[f.name] = _as_str_map(where, raw, _SECTION_KEYS)
        elif f.name == "messages":
            values[f.name] = _as_str_map(where, raw, tuple(EN.messages))
        elif isinstance(getattr(EN, f.name), tuple):
            items = _as_str_tuple(where, raw)
            expected_len = _TUPLE_LENGTHS.get(f.name)
            if expected_len is not None and len(items) != expected_len:
                raise _config_error(f"{where} must have exactly {expected_len} entries")
            values[f.name] = items
        else:
            values[f.name] = _as_str(where, raw)
    return LanguagePack(**values)


def load_language_pack(path: str | Path) -> LanguagePack:
    """Load a language pack YAML file (keys are :class:`LanguagePack` field names)."""
    p = Path(path)
    from issuesmith.config import ConfigError
    from issuesmith.errors import read_user_text

    text = read_user_text(p, what="language pack", error=ConfigError)
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise _config_error(f"invalid YAML in language pack {p}: {exc}") from exc
    return language_pack_from_mapping(raw, source=f"language pack {p}")
