---
name: operate-line
description: Read queue and Issue state and choose the next action when work is waiting or stalled. Use after enqueue or when the line stops moving.
---

# Operate the production line

Observe with commands; let their JSON/text answer what is blocked and what you may do. Default: read and report. Andons with `issue: 0` have no actions, cannot be answered and close by themselves when their condition clears. Answer an andon only when your operator allows it **and** `issuesmith andon list --json` (MCP: `issuesmith_andon_list`) shows `actions[].agent_may_answer` true for that action—then use `issuesmith andon answer <andon_id> <action> --by agent` (MCP: `issuesmith_andon_answer`, which accepts only actions with `agent_may_answer` true).

Where a step names an MCP tool, an agent that has only MCP uses the tool; it returns the same JSON as the command. Tools that change state act on the real queue and forge.

## Read first

Before changing anything, read the queue status (`issuesmith queue status --json`, MCP `issuesmith_queue_status`) and the open andons (`issuesmith andon list --json`, MCP `issuesmith_andon_list`). Choose the action from what they say.

## What has no MCP tool

Operations that are one-off or cannot be undone have no MCP tool; a person runs them with the CLI. Examples: `queue migrate`, `labels reset`, `milestone consolidate`, `convert-to-milestone`, `engine switch`, `engine clear`. The `reason` column of `OPERATIONS` in `src/issuesmith/operations.py` gives the reason for each; do not copy the list here. If one of them is needed, report it and stop.

## Read state

- `issuesmith queue status --json` (MCP: `issuesmith_queue_status`) — `in_flight`, `plan[]` (`decision`, `reason`, `detail` = why dispatch skipped), `wait_reasons[]` (`wait_reason`, `wait_label`, `idle_remaining_minutes`), `observe_andons[]` (open andons without an Issue), `blocks`
- `issuesmith milestone status <parent> [--json]` (MCP: `issuesmith_milestone_status`) — milestone parents
- Issue labels — `<phase>-ready` → `<phase>-running` → `<phase>-done`; andon kinds appear as `andon-<kind>`

## Label → next move

| Labels | Action |
|--------|--------|
| None, or latest phase is `*-done` without a follow-up enqueue | Enqueue the next phase if appropriate |
| `issuesmith:<phase>-ready` or `*-running` | Wait |
| `issuesmith:<phase>-done` (terminal for that phase) | Nothing, or enqueue the next phase |
| `issuesmith:andon-*` | Read andon JSON; report (answer only per policy above) |

## Andon

```bash
issuesmith andon list --json    # add --all for answered items
```

MCP: `issuesmith_andon_list`.

Before answering, read the diagnosis:

```bash
issuesmith andon diagnose --json
```

MCP: `issuesmith_andon_diagnose` without `apply`. Read-only use only; do not apply a fix before you have read the diagnosis.

**Kinds**: `decision` (human judgment), `blocked` (preconditions), `broken` (step failed).

**Options** (action strings): `resume`, `resume_from_<step>`, `widen:<files>`, `redesign`, `split`, `reject`, `design_changed`, `premise_confirmed`.
Any other action string is refused with `INVALID_VALUE` and leaves the andon open. `allow_paths` entries must be relative paths inside the repository, without `..`.
`premise_confirmed` answers a `design.not_needed` andon: a person confirms the Issue is needed, and the design step reruns (forced) without the premise check. `resume_from_design` on that andon reruns design with the check active after the Issue was rewritten. Agents never answer a `design.not_needed` andon.
Each step dispatch re-reads `allow_paths` from the current Issue body, so YAML edits or `widen:<files>` apply on the next resume; `target_repo` and `base_branch` stay fixed from the first dispatch.
`design_changed` is offered alone when the Issue's Design or Acceptance Criteria changed after `prepare` created the worktree; it deletes the worktree and its branch (local and remote) and resumes from the prepare step. While the design differs, other resume answers (`resume`, `resume_from_<step>`, `premise_confirmed`, `widen:<files>`) are refused and the error names `design_changed`. Agents never answer `design_changed`.
`redesign` (offered for steps after the design phase) clears the design and later phase labels and starts a new design generation; when design finishes, `then` requests a new develop run from the queue, which starts it on a later tick. Agents never answer `redesign`.
`reject` stops work on that Issue: issuesmith closes any open PR for the Issue (with a comment naming the andon id), removes `*-running` and `andon-*` labels, drops the Issue from the queue (in-flight and waiting requests), and closes the Issue as `not_planned`.

Read each item's `cause`, `fix_kinds`, and `actions[]` before answering.

- `line_defect`: the line or its configuration is wrong (for example `error[CONFIG_ERROR]` in a `task.failed` andon); fix the line, not the Issue. A `review.<step>.model_unavailable` andon means the review engine refused its model: set an available model in `engines.<role>`, then a person resumes from the step.
- `transient`: a passing condition such as all engines being paused; wait and rerun or resume.
- `base_failure`: every test the repair gave up on already fails on the base branch; editing the Issue does not help. Fix the base branch first (`fix_line`), then resume. Agents do not answer it.

```bash
issuesmith andon answer <andon_id> <action> --by agent
```

`--by` is required unless stdin is a terminal outside a DAG job; an agent always passes `--by agent`.

MCP: `issuesmith_andon_answer` (recorded as `agent`; only actions with `agent_may_answer` true).

If the chosen action would resume from a step while an upstream step has not succeeded, the CLI refuses the answer (non-zero exit, prints valid alternatives) and leaves the andon open. In that case `actions[]` from `andon list --json` names `resume_from_<root failed step>` instead of the blocked target.

A `repair_limit` andon on `verify` or `review` has two sources: the check step's own limit (`run_check`: no progress for `repair.max` attempts, or `repair.max` plus the initial blocking violations in total) and ghdag's `redo.max` in the workflow (summary `requires evaluation failed after redo limit in step <step>`). Each attempt is a separate ghdag task with its own result file, so read the `issuesmith-redo` sections of the attempts to see how the violations changed.

For a `repair_limit` andon, `actions[]` recommends `resume_from_<nearest upstream step with a template>` (`implement` on the develop line), because resuming the failed step re-checks unchanged code. The resume carries the review findings into the `implement` order and restarts the redo count of the steps that run again; if `implement` leaves the rejected head unchanged it raises `implement.findings_unaddressed` instead of reporting success.

The exception is cause `review_failed` (the review still rejects after the last repair): no resume is the default, because the implementer and the reviewer disagree about the Issue and a rerun ends in another reject. The resumes stay listed with `source: repeated`. Edit the Issue (or override the review) before choosing a resume.

## Resume generations

- Same generation from a step: `issuesmith resume N --from <step>` (add `--force` to redo succeeded steps)
- New generation: `issuesmith resume N --phase <phase>`
- Rebuild the worktree after a design change: `issuesmith resume N --rebuild`

MCP: `issuesmith_resume` takes `from_step` or `phase` and never forces or rebuilds; `--force` and `--rebuild` are CLI only. For a milestone parent use `issuesmith_milestone_resume`.

## Engines

```bash
issuesmith engine show [--json]
issuesmith engine check [--json]
issuesmith engine switch {design|implementation|review} <engine> [--model …]
issuesmith engine clear <engine> [--kind budget|failure|manual|drain]
```

`engine check` checks the command of every engine in each role's routes and the models of both tiers (heavy and light) against the allowlist. An engine registered through `engine_modules` is checked like a built-in one.

MCP: `issuesmith_engine_show`, `issuesmith_engine_check`. `engine switch` and `engine clear` have no MCP tool; a person runs them.

Never edit engine state files by hand. When `queue status` `plan[].detail` mentions a paused engine, read `engine show`, then ask a person to run `clear` or `switch`.

## Queue maintenance

```bash
issuesmith queue unblock [--kind …] [--scope …]
issuesmith queue dequeue --request-id <id> [--reason …]
issuesmith queue release --issue N
issuesmith queue migrate [--dry-run]
```

MCP: `issuesmith_queue_unblock` (needs `kind` or `scope`), `issuesmith_queue_dequeue` (needs a non-empty `reason`), `issuesmith_queue_release`, `issuesmith_queue_doctor`. `queue migrate` has no MCP tool.

Read `queue status` reasons before any of these. Run `queue migrate` when a queue command fails with `CONFIG_ERROR` naming legacy keys.

## Other commands

- `issuesmith convert-to-milestone N [--dry-run]` — turn a single Issue into a milestone parent
- `issuesmith doctor --json` (MCP: `issuesmith_doctor`) — environment and config checks

## Enqueue (when labels allow)

```bash
issuesmith queue enqueue --issue N --phase <phase> \
  --source <source> --actor-kind {human|automation} \
  --priority {high|normal|low} --requested-by <name>
```

MCP: `issuesmith_queue_enqueue` always enqueues as automation and never forces. Take `<phase>` from `issuesmith config show` → `phases` (MCP `issuesmith_config_show`).

One enqueue per invocation; do not poll for completion.