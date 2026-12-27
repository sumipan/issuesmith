---
name: report-line
description: Read line-wide state and report only what needs human attention. Use for periodic briefings when andons or halts must reach a person.
---

# Report the production line

Read the line end to end; report only what needs a human. Read before you say anything: use the commands below first. Change nothing—no andon answers, enqueue, label edits, or file writes. You may name a next step; do not run it. For operations, use the operate-line skill (by name); do not copy its command tables or label→action matrix here.

## What to read

Use `--json` on every command below. Keys are those observed in live output on your issuesmith version; do not invent fields.

- `issuesmith andon list --json` (MCP: `issuesmith_andon_list`) — unanswered andons only (do not pass `--all`). Each item: `issue`, `kind`, `summary`, `cause`, `actions[].action`. Andons that belong to no Issue (`main_red`, `github_api_low`) have `issue: 0`, no actions and close by themselves
- `issuesmith queue status --json` (MCP: `issuesmith_queue_status`) — `blocks[]` (`scope`, `kind`, `reason`), `stopped`, `in_flight`, `observe_andons[]` (`id`, `kind`, `summary`), `plan[]` (`decision`, `reason`, `detail`)
- `issuesmith lanes check --json` (MCP: `issuesmith_lanes_check`) — only when a lane ledger is configured (`paths.lanes`). If lanes are unset and the command errors, skip this item. Read `escalations[]` (`kind`, `summary`), `lane_status`, `halt`, `api_low`. Do not pass `--apply` or `--out`
- When the caller asks for period numbers: `issuesmith metrics rework --since <YYYY-MM-DD> --json` (MCP: `issuesmith_metrics_rework`), `issuesmith metrics leadtime --since <YYYY-MM-DD> --json` (MCP: `issuesmith_metrics_leadtime`)
- Engine pauses: do not run the engine commands here. If `queue status` `plan[].detail` mentions a paused engine, quote that text; use operate-line for engine commands

Do not run state-changing commands or tools: `issuesmith andon answer` (`issuesmith_andon_answer`), `issuesmith queue enqueue` (`issuesmith_queue_enqueue`), the `--apply` and `--out` options of `lanes check`, or manual label changes.

## Report order

1. **Human decisions pending** — unanswered andons. Per `issue`: one line from the leading `summary`, then selectable `actions[].action` values
2. **Line halted or blocked** — `blocks[]` (`scope`, `kind`, `reason`), paused-engine text from `plan[].detail`, and `api_low` when lanes check ran
3. **Long waits** — `escalations` from lanes check. Without a lane ledger, only when the caller supplied a prior report: `plan[]` rows still present with the same `reason` as before. Do not set elapsed-time thresholds in this skill
4. **Period metrics** — rework and leadtime JSON only when the caller requested them

## Omit

- Healthy motion (`in_flight` work that is progressing)
- Wait-only plan rows (`plan[].decision` is `wait` because of capacity or dependency waits)
- Andon-backed stops in `stopped` when already covered under andons (do not duplicate)

If nothing needs a human, return a single line that the line is healthy.

## Wording

Pass through `reason`, `blocks[].reason`, andon `kind`, and `escalations[].kind` verbatim from command output so people can search and act with the same terms.

## Delta reports

When the caller passes a previous report, describe only what changed since then. If nothing changed, say so in one line.

## Out of scope

When to run this report, where to publish it, and who speaks are operator choices—not defined in this skill.