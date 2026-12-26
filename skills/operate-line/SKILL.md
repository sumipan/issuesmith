---
name: operate-line
description: Read queue and Issue state and choose the next action when work is waiting or stalled. Use after enqueue or when the line stops moving.
---

# Operate the production line

Observe with commands; let their JSON/text answer what is blocked and what you may do. Default: read and report. Answer an andon only when your operator allows it **and** `issuesmith andon list --json` shows `actions[].agent_may_answer` true for that action—then use `issuesmith andon answer <andon_id> <action> --by agent`.

## Read state

- `issuesmith queue status --json` — `in_flight`, `plan[]` (`decision`, `reason`, `detail` = why dispatch skipped), `wait_reasons[]` (`wait_reason`, `wait_label`, `idle_remaining_minutes`), `blocks`
- `issuesmith milestone status <parent> [--json]` — milestone parents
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

**Kinds**: `decision` (human judgment), `blocked` (preconditions), `broken` (step failed).

**Options** (action strings): `resume`, `resume_from_<step>`, `widen:<files>`, `redesign`, `split`, `reject`, `design_changed`, `premise_confirmed`.
`premise_confirmed` answers a `design.not_needed` andon: a person confirms the Issue is needed, and the design step reruns (forced) without the premise check. `resume_from_design` on that andon reruns design with the check active after the Issue was rewritten. Agents never answer a `design.not_needed` andon.
Each step dispatch re-reads `allow_paths` from the current Issue body, so YAML edits or `widen:<files>` apply on the next resume; `target_repo` and `base_branch` stay fixed from the first dispatch.
`design_changed` is offered alone when the Issue's Design or Acceptance Criteria changed after `prepare` created the worktree; it deletes the worktree and its branch (local and remote) and resumes from the prepare step. Agents never answer `design_changed`.
`redesign` (offered for steps after the design phase) clears the design and later phase labels and starts a new design generation; when design finishes, `then` starts a new develop run. Agents never answer `redesign`.
`reject` stops work on that Issue: issuesmith closes any open PR for the Issue (with a comment naming the andon id), removes `*-running` and `andon-*` labels, drops the Issue from the queue (in-flight and waiting requests), and closes the Issue as `not_planned`.

Read each item's `cause`, `fix_kinds`, and `actions[]` before answering.

```bash
issuesmith andon answer <andon_id> <action> [--by human|agent]
```

If the chosen action would resume from a step while an upstream step has not succeeded, the CLI refuses the answer (non-zero exit, prints valid alternatives) and leaves the andon open. In that case `actions[]` from `andon list --json` names `resume_from_<root failed step>` instead of the blocked target.

A `repair_limit` andon on `verify` or `review` has two sources: the check step's own limit (`run_check`: no progress for `repair.max` attempts, or `repair.max` plus the initial blocking violations in total) and ghdag's `redo.max` in the workflow (summary `requires evaluation failed after redo limit in step <step>`). Each attempt is a separate ghdag task with its own result file, so read the `issuesmith-redo` sections of the attempts to see how the violations changed.

For a `repair_limit` andon, `actions[]` recommends `resume_from_<nearest upstream step with a template>` (`implement` on the develop line), because resuming the failed step re-checks unchanged code. The resume carries the review findings into the `implement` order and restarts the redo count of the steps that run again; if `implement` leaves the rejected head unchanged it raises `implement.findings_unaddressed` instead of reporting success.

The exception is cause `review_failed` (the review still rejects after the last repair): no resume is the default, because the implementer and the reviewer disagree about the Issue and a rerun ends in another reject. The resumes stay listed with `source: repeated`. Edit the Issue (or override the review) before choosing a resume.

## Resume generations

- Same generation from a step: `issuesmith resume N --from <step>` (add `--force` to redo succeeded steps)
- New generation: `issuesmith resume N --phase <phase>`
- Rebuild the worktree after a design change: `issuesmith resume N --rebuild`

## Engines

```bash
issuesmith engine show [--json]
issuesmith engine check [--json]
issuesmith engine switch {design|implementation} <engine> [--model …]
issuesmith engine clear <engine> [--kind budget|failure|manual|drain]
```

Never edit engine state files by hand. When `queue status` `plan[].detail` mentions a paused engine, use `engine show` then `clear` or `switch`.

## Queue maintenance

```bash
issuesmith queue unblock [--kind …] [--scope …]
issuesmith queue dequeue --request-id <id> [--reason …]
issuesmith queue release --issue N
issuesmith queue migrate [--dry-run]
```

Read `queue status` reasons before any of these. Run `queue migrate` when a queue command fails with `CONFIG_ERROR` naming legacy keys.

## Other commands

- `issuesmith convert-to-milestone N [--dry-run]` — turn a single Issue into a milestone parent
- `issuesmith doctor --json` — environment and config checks

## Enqueue (when labels allow)

```bash
issuesmith queue enqueue --issue N --phase {draft|sub|develop} \
  --source <source> --actor-kind {human|automation} \
  --priority {high|normal|low} --requested-by <name>
```

One enqueue per invocation; do not poll for completion.