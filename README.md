# issuesmith

issuesmith implements an **agent-first software factory**: a production line that moves a GitHub Issue from design through implementation, inspection, and merge. Deterministic Python gates judge what an LLM changed; **andons** pause the line with typed questions when progress cannot continue; after an answer, runs resume toward merge. Adopt the suite as a whole rather than cherry-picking pieces.

The package bundles design and merge gates, a request queue with triage, lane planning, LLM role switching, label projection, andons, and the single CLI workflow templates call. [ghdag](https://github.com/sumipan/ghdag) runs DAGs, polls labels, and advances phases; issuesmith owns the Issue-side gates and verbs in that loop.

**What it is not:** issuesmith is not a scheduler or DAG engine (use ghdag), and it does not call an LLM API. LLM steps run through engine CLIs (`claude`, `codex`, `cursor`) that ghdag dispatches. Production hosts still own wiring (`issuesmith.yaml`, `workflow.yml`); the wheel also ships a **reference develop line** (`issuesmith.lines.develop`) extractable with `config extract-line`.

## Status

![stability](https://img.shields.io/badge/stability-pre--1.0-orange)
[![version](https://img.shields.io/github/v/tag/sumipan/issuesmith?sort=semver&label=version)](https://github.com/sumipan/issuesmith/releases)
![ci](https://github.com/sumipan/issuesmith/actions/workflows/ci.yml/badge.svg?branch=main)
![python](https://img.shields.io/badge/python-%3E%3D3.14-blue)
![license](https://img.shields.io/badge/license-MIT-green)

issuesmith is pre-1.0. Public interfaces can change in any `0.Y.0` release. Breaking changes are listed in [CHANGELOG.md](./CHANGELOG.md).

To report a security vulnerability, see [SECURITY.md](./SECURITY.md).
## Installation

Replace `<tag>` with a tag from [GitHub releases](https://github.com/sumipan/issuesmith/releases) (for example the latest one).

```bash
# ghdag is not on PyPI either. Install it first from a git tag at or above
# the lower bound in pyproject.toml (ghdag>=0.167.0), then install issuesmith.
pip install "ghdag @ git+https://github.com/sumipan/ghdag.git@v0.167.0"

pip install "issuesmith[ghdag] @ git+https://github.com/sumipan/issuesmith.git@<tag>"
```

Gates, forge access, `observe`, `andon`, `lanes`, and `metrics` import ghdag, so install the `ghdag` extra unless another dependency already provides ghdag. The base install alone is:

```bash
pip install "issuesmith @ git+https://github.com/sumipan/issuesmith.git@<tag>"
```

| Item | Value |
|---|---|
| Python | `>=3.14` (tested on 3.14, 3.15) |
| Runtime dependencies | `pyyaml`, `ruamel.yaml`, `packaging`, `python-dotenv` |
| `[ghdag]` extra | `ghdag>=0.167.0` lower bound in this repo's `pyproject.toml` (`[project.optional-dependencies].ghdag` and `[dev]`); install ghdag from its git tag first, as above |
| `[dev]` extra | `pytest`, `pytest-cov`, `mypy`, `ruff`, plus the same ghdag lower bound as `[ghdag]` |
| Console script | `issuesmith` (`issuesmith.cli:main`) |

See [TESTING.md](./TESTING.md) for what tests should and should not pin.

## Quick Start

### Reference develop line (packaged)

The wheel ships a minimal **develop** phase. Step modules live under `issuesmith.lines.develop.*`; wiring files live in `issuesmith.lines.develop.files` and land on your host via `config extract-line`.

Your host root need not be a checkout of the repository you change. Set `host_is_repo_checkout: false`, list every target in `supported_repos`, and point `paths.external_dir` at your clone root (default `.claude/external`). Pipeline work runs in `paths.external_dir/<repo-name>/worktrees/...`; pull requests target `target_repo`, while Issues on configured `repo` close after merge.

| Piece | Role |
|---|---|
| `issuesmith.lines.develop.prepare` … `merge` | Step modules for `steps.<id>.module` |
| `issuesmith.lines.develop.hooks` (`DevelopLineHooks`) | ghdag runner hooks that record failures on the Issue |
| `config extract-line develop <dir>` | Materialize `issuesmith.yaml`, workflow, templates, and prompts under `<dir>` |
| Extracted `workflows/issuesmith.yml` | ghdag workflow (`issuesmith:develop-ready` → prepare → implement → verify → review → merge) |
| Extracted `workflows/develop/templates/*.md` | Shell templates calling `python3 -m issuesmith dispatch …` |
| Extracted `workflows/develop/prompts/*.md` | LLM orders |

**Host setup (summary):**

1. Install issuesmith at the pinned tag ([Installation](#installation)); reference modules ship inside the wheel.
2. Extract wiring once from the host repository root (fails if target paths already exist):

```bash
python3 -m issuesmith config extract-line develop .
```

3. Edit extracted `issuesmith.yaml`: set `repo`, `supported_repos`, engines, and paths. Step `module` values already reference `issuesmith.lines.develop.*`. The bundled engines route design and review to `[[claude, claude-opus-5-5]]` and implementation to `[[cursor, composer-2.5]]`; `composer-2.5` needs a ghdag release whose `cursor` model list contains it (ghdag 0.165.2 does not).

```yaml
steps:
  prepare:
    module: issuesmith.lines.develop.prepare
  implement:
    module: issuesmith.lines.develop.implement
  verify:
    module: issuesmith.lines.develop.verify
  review:
    module: issuesmith.lines.develop.review
  merge:
    module: issuesmith.lines.develop.merge
  repair:
    module: issuesmith.lines.develop.repair
```

4. Start the watcher from the host root:

```bash
mkdir -p jobs logs .pipeline-state
export ISSUESMITH_CONFIG=$PWD/issuesmith.yaml
python3 -m ghdag watch workflows --exec-jsonl jobs/exec.jsonl
python3 -m ghdag run jobs/exec.jsonl --hooks issuesmith.lines.develop.hooks
```

5. Label an Issue `issuesmith:develop-ready` with a fenced ```yaml block at the very top of the body (a `--- ... ---` block is not read) naming `target_repo`, `base_branch`, and change scope:

```yaml
target_repo: your-org/your-host
base_branch: main
allow_paths:
  - src/**
  - tests/**
```

`target_repo` must appear in `supported_repos`. The `## Changed Files` section uses a table whose header has the language pack's `change_table_columns` (default `| Repository | File path | Change type | Description |`); a table without the repository, path and type columns contributes no paths. An optional `## Acceptance Criteria` section with a fenced `yaml` block (`paths_must_exist`, `paths_must_not_exist`, `greps_must_be_empty`) lets `ac_format` and `ac_contract` enforce contract checks. The line calls `python3 -m issuesmith context`, then packaged prepare through merge.

**When the line stops:** Every develop step re-reads `allow_paths` from the current Issue body when dispatch starts, so edits to the YAML `allow_paths` list (or a `widen:<files>` andon answer) take effect on the next resume; `target_repo` and `base_branch` keep the values from the first dispatch for the existing worktree. Issues labeled `scope:milestone` halt at `prepare` with a `decision` andon before any worktree exists. Issue-shaped gate violations on `prepare` (`design_lint`, `ac_format`, `scope_breadth`, …) are not auto-repaired. Dispatch raises a `decision` andon such as `non-repairable gate violation in step prepare: <message>`. Fix the Issue body, then `python3 -m issuesmith andon answer <id> resume`. On `verify`, repairable failures may run the repair step twice; persistent violations open a `decision` andon (`pr_scope` can offer `widen:<files>`). Andons raised in steps after the design phase also offer `redesign`: it clears the design and later phase labels, starts a new design generation, and `then` continues into a new develop run when design finishes. When `prepare` reuses an existing branch or worktree that is behind `origin/<base>`, it catches up before `implement` by rebasing the branch onto `origin/<base>` (`ensure_base_included` with `discard_local_only=False`, so commits are never discarded on `prepare`). If the branch moved, the old base is recorded in git config (`branch.<branch>.issuesmithbasemoved`) and the `implement` prompt adds a note that the design was written against an older base. A rebase conflict on `prepare` aborts the rebase, leaves the branch unchanged, and raises a `decision` andon (`prepare.stale_base_conflict`) offering a manual rebase followed by resume from `implement`. The repair step also rebases onto `origin/<base>` before it calls the LLM (`ensure_base_included` with `discard_local_only=False`); a conflict there raises `p0.base_rebase_conflict`, and with `repair.push: true` the repair push uses a lease on the remote commit seen before the rebase. When `prepare` creates a worktree it records a fingerprint of the Design and Acceptance Criteria sections in the worktree's git directory (`issuesmith-design.json`; ticked check boxes, whitespace, the YAML block and other sections do not count); a resume from `prepare` or a later step of its phase, or a resume of that phase, stops with exit code 1 when the Design or Acceptance Criteria changed since then (or the record is malformed) and names `python3 -m issuesmith resume <issue> --rebuild`. `resume <issue> --rebuild` deletes the issue's branch on `origin` when it exists (that exact branch only), removes the worktree and the local branch, and resumes from the prepare step (the step whose module is `issuesmith.lines.develop.prepare`) with `--force`, so `prepare` creates a new branch from `origin/<base>` and records the new design; when the remote branch cannot be read, nothing changes and it returns 1. While the recorded design does not match, andons on that Issue offer only `design_changed`, which runs the same rebuild; agents never answer it. `base_freshness` on `verify` still catches bases that move during `implement`. A failed catch-up on `verify` raises a `decision` andon (`base_freshness.rebase_conflict` lists the conflicting files) offering `resume_from_verify` after the conflict is resolved by hand.

### Reference line gates by step

Gate ids for each step's `requires` list appear in the extracted `issuesmith.yaml`. Definitions are in [Gates](#gates).

| Step | `requires` gates |
|---|---|
| `prepare` | `deps`, `design_lint`, `ac_format`, `scope_coupling`, `allow_paths_forbidden`, `scope_breadth` |
| `verify` | `base_freshness`, `lint`, `tests`, `pr_scope`, `ac_contract` |
| `review` | `review` (bound gate; see [Gates](#gates)) |

Validate configuration:

```bash
python3 -m issuesmith doctor
python3 -m issuesmith config show
```

Custom pipelines define host `steps.<id>.module` implementations (see [Protocols and extension points](#protocols-and-extension-points)). Daily operations also use `python3 -m issuesmith andon list`, `python3 -m issuesmith observe --json`, and `python3 -m issuesmith queue tick`.

### Agent-oriented entry points

| Surface | Role |
|---|---|
| [llms.txt](./llms.txt) | Short index linking to this README, schemas, skills, and common CLI commands |
| `issuesmith mcp` | Stdio MCP server exposing read-only tools (see [MCP tools](#mcp-read-only-tools)) |
| [skills/file-issue/SKILL.md](skills/file-issue/SKILL.md) | Draft Issues the line accepts and enqueue them once |
| [skills/operate-line/SKILL.md](skills/operate-line/SKILL.md) | Read queue state and pick the next action when work stalls |
| [skills/report-line/SKILL.md](skills/report-line/SKILL.md) | Read line-wide state and report what needs human attention |

## CLI Reference

Run a command as `python3 -m issuesmith <command>` or through the `issuesmith` console script. Top-level commands are exactly the keys of `issuesmith.cli._HANDLERS` (24 commands). With no arguments, `issuesmith` prints a hint listing command names and exits with a usage error.

| Command | Description |
|---|---|
| `context` | ghdag context hook: Issue YAML metadata and step context |
| `gate-preflight` | Run a declared rule-class gate against an Issue body (`--gate`, `--body-file`) |
| `verify <step_id>` | Deterministic verify for a step with `steps.<id>.verify: design_doc` (`VERIFY_RECOVERY:` markers; `--prev-report FILE` adds oscillation detection) |
| `queue <subcommand>` | Request queue (see [queue](#queue-subcommands)) |
| `deps` | Extract and check Issue dependencies |
| `tier <step_id>` | Pick light or heavy model tier when `steps.<id>.tier` is set (`design_doc` or `pr_diff`) |
| `comments` | Pipeline comment filter |
| `gh` | Issue / PR helpers on the ghdag forge client, with label and target guards (does not shell out to the `gh` CLI) |
| `engine <subcommand>` | LLM role switcher and runner (see [engine](#engine-subcommands)) |
| `dispatch` | Live re-render runner for shell step bodies |
| `publish --issue N --branch B --base B --worktree W --repo R --issue-repo R [--allow-paths A] [--target-count N]` | Push the branch, run the version bump and open the PR |
| `labels reconcile [--fix] [--json]` | Report (or fix) managed-label divergences on all open Issues |
| `doctor` | Runtime environment health check |
| `version-bump --worktree W --base B` | Deterministic `pyproject.toml` bump and CHANGELOG fold (see below) |
| `resume <issue> --from <step>` / `resume <issue> --phase <phase>` / `resume <issue> --rebuild` | Resume a workflow; `--workflow`, `--handler`, `--mark-done STEP` (repeatable) and `--force` apply to `--from` |
| `andon <subcommand>` | Andon commands (see [andon](#andon-subcommands)) |
| `convert-to-milestone <issue> [--dry-run]` | Move an Issue that entered the develop path back to the milestone path |
| `milestone <subcommand>` | Milestone chain (see [milestone](#milestone-subcommands)) |
| `config <subcommand>` | `config show`, `config schema`, `config extract-line` (see [Configuration](#configuration)) |
| `observe [--apply] [--json]` | Collect observe events; `--apply` also runs the policy actions |
| `lanes check [--apply] [--json] [--out PATH]` | Lane ledger planning (see [lanes](#lanes-subcommands)) |
| `metrics rework [--since YYYY-MM-DD] [--issue N] [--audit PATH] [--json]` | Rework report from `paths.metrics` and an optional ghdag audit JSONL; `--since` uses `timezone` |
| `metrics leadtime [--since YYYY-MM-DD] [--issue N] [--json]` | Lead-time and wait metrics from queue and execution logs for a period |
| `preexisting-failures list [--json]` | Tests recorded as failing on the base branch (`issuesmith-preexisting-failures.jsonl` next to `paths.exec_jsonl`), newest first |
| `main-health` | Run `observe.main_health.command` on the base branch; writes `issuesmith-main-health.json` and command log `issuesmith-main-health.log` next to queue state |
| `mcp` | Stdio MCP server with read-only tools (see [MCP tools](#mcp-read-only-tools)) |

`version-bump` prints `VERSION_BUMP_TYPE` and `VERSION_BUMP_REASON`, then commits `chore: bump version to <new>`. It bumps Y (minor) when the diff adds or removes a public `def` / `class`, an `__all__` entry or a `[project.scripts]` / entry-point key, or when a commit carries a Conventional Commits breaking marker (`type!:` or `BREAKING CHANGE:`); otherwise it bumps Z (patch). It never changes X (major). When `CHANGELOG.md` has a non-empty `## Unreleased` section, the bump inserts the new release heading under it, so the Unreleased entries become the release notes of the bumped version (`ops.version_bump.fold_unreleased`).

Every top-level command accepts `--help` / `-h` and prints its usage without side effects. Help for nested subcommands (for example `metrics rework --help`) is not covered.

### MCP (read-only tools)

`issuesmith mcp` speaks newline-delimited JSON-RPC on stdio. Tool names come from `issuesmith.operations.OPERATIONS`:

| Tool | CLI equivalent |
|---|---|
| `issuesmith_andon_list` | `andon list --json` |
| `issuesmith_queue_status` | `queue status --json` |
| `issuesmith_lanes_check` | `lanes check --json` (no `--apply` / `--out`) |
| `issuesmith_metrics_rework` | `metrics rework --since … --json` |
| `issuesmith_metrics_leadtime` | `metrics leadtime --since … --json` |
| `issuesmith_preexisting_failures` | `preexisting-failures list --json` |

### `andon` subcommands

| Subcommand | Description |
|---|---|
| `andon list [--all] [--json]` | List open (unanswered) andons; `--json` adds `raised_at` and `notes` |
| `andon answer <andon-id> <action> [--by human\|agent]` | Post the answer, remove the label and call the resume hook. If the action would resume from a step whose upstream has not succeeded, the answer is refused (non-zero exit, alternatives printed) and the andon stays open; `andon list --json` `actions[]` offers `resume_from_<root failed step>` instead. For a `repair_limit` andon, `actions[]` recommends `resume_from_<nearest upstream step with a template>` (`implement` on the develop line), because resuming the failed step re-checks unchanged code |
| `andon auto-answer [--apply] [--json]` | Plan (or apply) the `andon.auto_answer` rules |
| `andon diagnose [--apply] [--json]` | Plan (or apply) deterministic diagnosis bundling and triggers |

### `engine` subcommands

| Subcommand | Description |
|---|---|
| `engine show [--json]` | Print the effective engine and model per role |
| `engine check` | Validate commands, models and workflow drift |
| `engine clear <engine> [--kind {budget,failure,manual,drain}]` | Clear quota pause sources for an engine (all kinds when `--kind` is omitted) |
| `engine switch <role> <engine> [--model M] [--light-model M]` | Switch one role (`design` or `implementation`) |
| `engine run-guarded <role> <template> --failure-status S [--cwd D] [--tier T] [--success S] [--emit-status S] [--requires-step ID] [vars...]` | Run an LLM template, then evaluate the step's `requires` gates |
| `engine run-verified <role> <template> --failure-status S --verify V --recover R [--max-loops N] [--recover-tier T] [--skip-verify-on S] ...` | Run with a verify / recover loop (`--max-loops` default 2, `--recover-tier` default `light`) |
| `engine run` / `engine exec` / `engine resolve` | Internal dispatch helpers (hidden from `--help`) |

`--tier` takes `light` or `heavy`. A step without a `module` runs as `engine run-guarded --requires-step <step_id>`. Pipeline stdout status uses ghdag reply blocks; see [Pipeline status (ghdag reply blocks)](#pipeline-status-ghdag-reply-blocks).

The `implementation` role does not pass `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_REPOSITORIES`, or `GITHUB_REPOSITORY` into the LLM child process. Order templates may read the issue design from a file via `${issue_body_file}` when the engine supplies that variable.

### `queue` subcommands

The queue files are located by `paths.queue`, `paths.queue_state` and `paths.queue_lock` in `issuesmith.yaml`; `ISSUESMITH_CONFIG` selects a different config file.

| Subcommand | Description |
|---|---|
| `queue enqueue --issue N --phase P --source S --actor-kind {human,automation} --priority {high,normal,low} --requested-by X [--force]` | Queue an Issue for a configured phase |
| `queue tick [--seed PATH]` | Triage and dispatch queued requests |
| `queue status [--json]` | Show queue state including `blocks[]` (scope, kind, reason, until, set_by); `--json` also emits a dispatch `plan` snapshot; each active request line shows its recorded wait reason (`wait=<label>`), with the minutes left for the settle wait |
| `queue doctor [--json]` | Report untracked in-flight Issues and stale in_flight entries of finished Issues; when the forge client cannot be built or the untracked check fails, it prints `error[FAILED]` with a hint and exits 1 without `doctor ok` |
| `queue unblock [--kind K] [--scope S]` | Remove matching entries from `blocks[]` |
| `queue dequeue --request-id ID [--reason R]` | Remove a request |
| `queue audit` | Check queue store integrity |
| `queue migrate [--dry-run]` | Convert the legacy `halt`, `halt_reason`, `halt_scope`, `halt_event` keys of the queue state file into one `blocks[]` entry and remove them; `--dry-run` prints the change and writes nothing |
| `queue release --issue N [--json]` | Remove an in-flight entry of any role when its DAG is not running (recovery only). Running labels may remain; the next tick will not re-register the issue until its DAG is running again. |

During `queue tick`, dispatch respects configured `concurrency`, lane `in_flight` caps, and `pipeline_not_idle`; it does not block the next dispatch until a prior Issue reaches a terminal label.

The night-queue seed file (`paths.seed`, default `configs/night-queue.yaml`) may set `window.start`, `window.end`, and `window.extra_sources`. Automation requests whose `source` is `night-queue`, `night-queue-seed`, or listed in `extra_sources` dispatch only inside that window; other automation sources are not window-gated unless listed there.

### `lanes` subcommands

`lanes` reads the ledger at `paths.lanes` and exits with an error when that key is not set or the ledger is invalid.

| Subcommand | Description |
|---|---|
| `lanes check [--apply] [--json] [--out PATH]` | Plan slots, candidates, enqueues and escalations per lane; `--apply` enqueues the plan (skipped while the GitHub API budget is low) |

Ledger keys: `lanes` (lane name to Issue numbers), `hold`, `backlog`, `high`, `high_labels`, `queued_stale_minutes` (`30`), `api_min_remaining` (`api_brake.min_remaining`), `report_since`, `workflows`, `default_workflow`. Any other top-level key makes `load_ledger` raise `ConfigError`.

Integer values (list items, `queued_stale_minutes`, `api_min_remaining`) must be integers or decimal strings. `hold`, `backlog`, `high` and each lane value must be lists. A bad value, or broken YAML, makes `load_ledger` raise `ConfigError` naming the key path.

`lanes check --json` top-level keys: `slots`, `candidates`, `enqueue`, `escalations`, `waits`, `halt`, `lane_status`, `in_flight`, `held`, `queued`, `queued_reasons`, `api_remaining`, `api_low`, `has_work`, `generated_at`. Each `candidates` row includes `lane`, `issue`, `phase`, `depth`, `priority`. Each `enqueue` row includes `lane`, `issue`, `phase`, `engine`, `priority`.

### `milestone` subcommands

| Subcommand | Description |
|---|---|
| `milestone status <parent>` | Show the milestone chain status |
| `milestone resume <parent>` | Resume milestone chain progress |
| `milestone consolidate <child> --into <sibling>` | Mark a child as consolidated into a sibling so the chain treats it as merged when the sibling merges |

## Output contract

Commands routed through `issuesmith.cli` print usage errors to **stderr** in a machine-readable form:

- The first line is `error[<CODE>]: <message>` where `<CODE>` is one of the [CLI error codes](#cli-error-codes), or a ghdag error code for upstream `GhdagError` failures.
- When a fix is obvious, following lines use `hint: <text>` (for example a list of valid commands or options).
- Invalid user input must not print a Python traceback.
- `issuesmith --help` / `issuesmith -h` prints `_USAGE` on stdout and exits **0**. `issuesmith` with no arguments fails with `error[MISSING_ARGUMENT]` and a `hint:` listing the commands (exit **2**).

`IssuesmithError` (`issuesmith.errors`) carries a `code` from the same vocabulary; handlers map it through `fail()` so stderr matches the [CLI error codes](#cli-error-codes) table. `GhdagError` failures that reach `issuesmith.cli.main` use the same `error[<CODE>]:` / `hint:` / `--json` shape with ghdag's own `code`; `fail()` exits **1** for any code not in `ERROR_EXIT`.

Module-level parsers under `issuesmith.cli` and dedicated modules (`queue`, `engine`, `metrics rework`, `metrics leadtime`, `publish`, `version-bump`, `labels`, `andon`, `config`, `lanes`, `observe`, `doctor`, …) use this contract on usage mistakes. `gh` runs its own ready-label and `--repo` checks through the contract, then forwards everything else to `ghdag.github_cli`, whose usage errors keep ghdag's stderr shapes. When `ISSUESMITH_READ_ONLY` is set, disallowed commands fail with `error[READ_ONLY]` (exit **1**).

### Pipeline status (ghdag reply blocks)

LLM steps, `engine run-guarded`, `engine run-verified`, and workflow `dispatch` finish **stdout** with one top-level ghdag reply block (fenced `ghdag` code) instead of a bare `PIPELINE_STATUS:` line. Success and failure use `status: ok` / `status: failed` with `code:` (for example `IMPL_DONE`, `CP2_FAIL`); quota pauses use `status: wait_quota` with `engines:` and optional `after:`.

### `--json` commands

| Command | JSON top-level shape |
|---|---|
| `andon list --json` | `list` of andon records (adds `raised_at` and `notes` vs plain list) |
| `andon auto-answer --json` | plan object |
| `andon diagnose --json` | `bundled`, `requested`, `failures` |
| `config show` | resolved configuration object (always JSON on stdout) |
| `doctor --json` | `list` of `{"name", "ok", "detail"}` checks |
| `labels reconcile --json` | report object |
| `lanes check --json` | keys listed under [lanes subcommands](#lanes-subcommands) |
| `metrics rework --json` | rework report object |
| `metrics leadtime --json` | lead-time report object |
| `preexisting-failures list --json` | `list` of failure records (`recorded_at`, `target_repo`, `base_branch`, `issue`, `step`, `test_id`, `file`, `base_commit`, `command`) |
| `milestone status <parent> --json` | `parent`, `state`, `stage`, `children`, `next`, … |
| `observe --json` | `list` of observe events |
| `queue status --json` | queue snapshot with `blocks` plus `plan` entries `waiting_split` (manual mode parents ready to split), `halted_chains`, and `wait_reasons` (recorded wait reason per active request, with `idle_remaining_minutes` for the settle wait). `blocks` is the only stop signal: an empty list means the queue is not blocked. |
| `queue doctor --json` | `ok`, `orphan_active_order_ids`, `untracked_running_issues`, `stale_in_flight_issues`, `waiting_split_issues`, `halted_chain_parents` |
| `queue release --issue N --json` | release result object |
| `engine show --json` | `state_source`, `roles` (`role` / `engine` / `model` per row) |

`paths.metrics` JSONL contracts (backward compatible additions):

- `requires_repair` may include optional `violations`: a list of `{"rule_id", "location", "message"}` objects (same shape as `serialize_violations`).
- `andon_on_raise_failed` is written when the `andon.on_raise` command cannot be started: `event`, `andon_id`, `issue`, `step`, `kind`, `error`. Rework aggregation ignores it (not in `metrics_rework` `_EVENT_NAMES`).
- `verify_check` is written by design-doc verify (`issuesmith verify <step> <issue>`): `event`, `step`, `issue`, `rule_ids`, and `violations` (empty lists on PASS). Rework aggregation ignores `verify_check` rows.
- `requires_waived` is written when requires evaluation reaches the auto-fix round limit (`_MAX_AUTO_FIX_ROUNDS`) and waives allowed violations at that cap: `event`, `step`, `issue`, `rule_ids` (waived rule ids), `origin` (`requires` or `accepts`), and `violations` (waived violations as `{"rule_id", "location", "message"}` objects, same shape as `serialize_violations`). Only `base_freshness.behind_base` is waivable (`_WAIVABLE_AT_AUTO_FIX_LIMIT`); other auto-fixable violations at the cap go to repair instead. Rework aggregation ignores `requires_waived` rows (not in `metrics_rework` `_EVENT_NAMES`).
- `andon_answered` rows (from `andon.answer` / `andon answer`, `apply_auto_answers`, or `answer_if_open`) include `action` (the chosen action string) and `answered_by` (who answered). Vocabulary for `answered_by`:

  | Value | Meaning | Written by |
  |---|---|---|
  | `human` | A person | `answer` default / `andon answer` default |
  | `agent` | An agent | `answer(..., answered_by="agent")` / `andon answer ... --by agent` |
  | `rule:<name>` | An `andon.auto_answer` rule (`<name>` is the rule name) | `apply_auto_answers` |
  | `observe` | Observe auto-closed the andon when its condition cleared | `answer_if_open` only |

## Public API

Supported Python imports are limited to seven modules (`issuesmith.__all__` is empty). The CLI (`python3 -m issuesmith` / `issuesmith`) and `module.path:attr` hooks in `issuesmith.yaml` are separate extension surfaces. Each module below lists its `__all__` names; names starting with `_` are internal.

| Module | Symbols |
|---|---|
| `issuesmith.andon` | `AndonRecord`, `raise_andon` |
| `issuesmith.config` | `IssuesmithConfig`, `get_config`, `load_config` |
| `issuesmith.contract` | `Andon`, `MetadataViolation`, `RetryReason`, `RetrySignal`, `StepConfig`, `StepContext`, `StepResult`, `get_section`, `parse_allow_paths_from_ctx`, `parse_issue_metadata`, `validate_issue_metadata` |
| `issuesmith.forge` | `ForgePort`, `GitHubClient`, `get_forge` |
| `issuesmith.gates` | `GateBuildContext`, `GateBuildError`, `GateEntry`, `PreconditionContext`, `RequiresGate`, `Violation`, `external_target_state`, `normalize_allow_path` |
| `issuesmith.queue` | `QueueBlock`, `QueueStore` |
| `issuesmith.verbs` | `close_issue`, `map_step_result`, `resolve`, `run_guarded`, `run_verified` |

Deeper import paths (for example `issuesmith.engine`, `issuesmith.merge`, or other subpackages) may still resolve while the interface shrinks, but they are not part of the supported public API and may change or be removed in any release.

Gate ids usable in `steps.*.requires`: `ac_complete`, `ac_contract`, `ac_format`, `allow_paths_forbidden`, `base_freshness`, `change_table_scope`, `deps`, `deps_format`, `design_lint`, `external_leak`, `lint`, `migration_plan`, `milestone_consistency`, `milestone_subdesign`, `pin_bump`, `pr_scope`, `publish_diff`, `scope`, `scope_breadth`, `scope_coupling`, `scope_size`, `tests` (`GATE_REGISTRY`), plus `review` (`STEP_BOUND_GATES`; needs `steps.<id>.review`). A `module.path:attr` reference loads an external gate.

### Protocols and extension points

- `steps.<id>.module` names a host-side Python module that implements `run(ctx: StepContext, step: StepConfig) -> StepResult` (types in `issuesmith.contract`). When `module` is omitted, the step is an LLM step executed via `engine run-guarded`.
- `steps.*.requires` may reference a host gate as `module.path:attr` where `attr` is a public `issuesmith.gates.GateEntry`. `GateEntry.build(GateBuildContext)` returns a `RequiresGate` whose `check(body: str, labels: list[str]) -> list` reports violations.
- `phases[].advance_when` and `steps.*.requires` accept `module.path:attr` references, so a host can add predicates and gates without changing issuesmith.
- Language packs replace the Issue-body vocabulary and posted text (see [Language packs](#language-packs)).

### Public API Stability

issuesmith is pre-1.0 and follows `0.Y.Z`: a `Y` bump may change or remove public API, a `Z` bump does not. The seven modules in the [Public API](#public-api) table are the supported surface; anything else may change in any release. Bundled reference-line step modules and the files under `issuesmith.lines.*/files/` may change in `0.Y.0` releases; module path changes are listed under Breaking in [CHANGELOG.md](./CHANGELOG.md).

### Deprecated API

No symbols are currently deprecated. Retired interfaces are listed under Deprecated and Removed in [CHANGELOG.md](./CHANGELOG.md); they must not reappear in the CLI or Public API tables above.

## Architecture

ghdag's `WorkflowDispatcher` drives workflow timing: label polling, DAG edges, and idempotent phase transitions. issuesmith supplies gates, step helpers, and CLIs that shell templates invoke. A phase advances when its `preconditions` labels are present, `excludes` labels are absent, and every `advance_when` predicate passes. After a step completes, `requires` gates run; auto-fixable violations are repaired in place, while others trigger `steps.*.repair` or an andon (`steps.*.andon_when`). Step label writes go through `forge_guard`; `projection` derives managed labels written only by `ops/labels.project_issue`.

| Module | Role |
|---|---|
| `issuesmith` | issuesmith — tools for ghdag workflows |
| `issuesmith.__main__` | Entry point for ``python3 -m issuesmith``. |
| `issuesmith.ac_complete_entry` | ac_complete_entry.py — acceptance-criteria completion gate entry point |
| `issuesmith.ac_contract` | ac_contract.py — extract and run the AC YAML contract (paths_must_exist etc.). |
| `issuesmith.andon` | Andon (paper lantern) — typed stop-the-line signals posted as Issue comment yaml blocks; the posted record class is `AndonRecord`. |
| `issuesmith.body_editor` | Utilities for deterministically editing H2 sections of an Issue body. |
| `issuesmith.branch_reuse` | branch_reuse.py — locate and record reusable previous-generation branches. |
| `issuesmith.cli` | Unified issuesmith CLI (``python3 -m issuesmith <subcommand>``). |
| `issuesmith.cli_errors` | Shared CLI usage-error contract for issuesmith command modules. |
| `issuesmith.config` | issuesmith instance configuration (issuesmith.yaml). |
| `issuesmith.context_hook` | context_hook.py — ghdag context_hook for issuesmith |
| `issuesmith.contract` | Canonical contract types and extractors for issuesmith (#3487, #4272). |
| `issuesmith.convert_to_milestone` | convert-to-milestone — move an Issue that wrongly entered the develop path back to the milestone path. |
| `issuesmith.dep_extractor` | Deterministic dependency extraction and verification for issuesmith B1. |
| `issuesmith.design_lint_entry` | design_lint_entry.py — design-lint pattern check gate entry point |
| `issuesmith.design_snapshot` | Design fingerprint recorded per worktree; detects design edits before resume. |
| `issuesmith.diagnose` | Deterministic diagnosis planning: bundle open andons or request one diagnose DAG run. |
| `issuesmith.engine` | Switch and run issuesmith LLM roles. |
| `issuesmith.engine_route` | Pure route construction for (engine, model) candidate lists (#6681, #6682). |
| `issuesmith.errors` | Shared exception base for issuesmith runtime failures. |
| `issuesmith.flaky_tests` | Out-of-scope flaky test tracking issues (#8993). |
| `issuesmith.forge` | Public re-exports of ghdag.forge for host consumers. |
| `issuesmith.forge_api` | Typed entry point for raw REST calls on forge clients (#3611). |
| `issuesmith.forge_guard` | Keep steps from writing labels through the forge (#4807). |
| `issuesmith.gate_registry` | Rule-class gate registry types (stdlib-only; no ghdag dependency). |
| `issuesmith.gate_rules` | __init__ |
| `issuesmith.gate_rules.ac_complete_rules` | ac_complete_rules |
| `issuesmith.gate_rules.ac_format_rules` | ac_format_rules |
| `issuesmith.gate_rules.allow_paths_forbidden` | Detect allow_paths entries that overlap host forbidden_pr_paths (#5408). |
| `issuesmith.gate_rules.change_table_scope` | B1 gate: change-table rows must fall within YAML allow_paths (#5589). |
| `issuesmith.gate_rules.common` | common |
| `issuesmith.gate_rules.deps_format` | Dependencies section format gate — unparsed #N refs without forge calls. |
| `issuesmith.gate_rules.design_lint_rules` | design_lint_rules |
| `issuesmith.gate_rules.migration_plan_rules` | migration_plan_rules |
| `issuesmith.gate_rules.milestone_consistency` | milestone_consistency — detect a sub-issue split plan without the scope:milestone label. |
| `issuesmith.gate_rules.milestone_subdesign_rules` | milestone_subdesign_rules |
| `issuesmith.gate_rules.pin_bump` | Reject feature Issues that change dependency pins in pyproject.toml. |
| `issuesmith.gate_rules.scope_breadth` | CP1 allow_paths breadth gate (#3427). |
| `issuesmith.gate_rules.scope_coupling` | CP1/B1 scope coupling gate (#3520). |
| `issuesmith.gate_rules.scope_size` | B1 Issue size gate. |
| `issuesmith.gates` | issuesmith.gates — unified gate public API with Verdict return type. |
| `issuesmith.gates.ac_contract` | Acceptance contract gate — paths and greps_must_be_empty on a worktree. |
| `issuesmith.gates.base` | Gate protocol and ContractInput for requires evaluation (#3626). |
| `issuesmith.gates.command` | Configurable lint/tests gates driven by issuesmith.yaml commands (#7788). |
| `issuesmith.gates.dep` | Dependency gate — wraps dep_extractor.check_dependencies to return unified Verdict. |
| `issuesmith.gates.pr_scope` | PR scope gate — wraps pr_scope.check_pr_diff_scope to return unified Verdict. |
| `issuesmith.gates.review` | LLM review gate for requires evaluation (#4986). |
| `issuesmith.gates.scope` | Scope gate — wraps issuesmith.scope_gate to return unified Verdict. |
| `issuesmith.gates.worktree` | Worktree gates: external_leak, base_freshness (#3626), publish_diff (#7031). |
| `issuesmith.ghdag_trigger` | Build the `ghdag trigger` argv and cwd from config. |
| `issuesmith.github_api` | github_api |
| `issuesmith.issue_outcome` | Single definition of whether an Issue has finished (close reason only). |
| `issuesmith.lanes` | Lane ledger planning: capacity, candidates, enqueue, and patrol report (#4792). |
| `issuesmith.language` | Language packs: host-facing vocabulary and GitHub-posted text. |
| `issuesmith.lines` | Bundled reference production lines and file extract helpers. |
| `issuesmith.lines.develop` | Reference develop-line step modules shipped with the issuesmith package. |
| `issuesmith.lines.develop.design` | Run the design LLM step for the reference develop line. |
| `issuesmith.lines.develop.diagnose` | Deterministic diagnosis step for the reference develop line. |
| `issuesmith.lines.develop.hooks` | ghdag runner hooks for the reference develop line (failure record on the Issue). |
| `issuesmith.lines.develop.implement` | Run the implementation LLM for the reference develop line. |
| `issuesmith.lines.develop.merge` | Publish, open or find a PR, merge, and finalize the reference develop line. |
| `issuesmith.lines.develop.pin` | Deterministic dependency pin bump step for the reference develop line. |
| `issuesmith.lines.develop.prepare` | Prepare a git worktree for the reference develop line. |
| `issuesmith.lines.develop.publish` | Develop line publish step: push branch and open or reuse a PR. |
| `issuesmith.lines.develop.repair` | Repair step for requires violations in the reference develop line (#4276). |
| `issuesmith.lines.develop.review` | Review step: branch freshness check, then review dispatch via requires. |
| `issuesmith.lines.develop.split` | Create child Issues from a milestone split plan (reference develop line). |
| `issuesmith.lines.develop.verify` | Verify step placeholder; gates run via dispatch requires. |
| `issuesmith.mcp` | MCP tool registry for issuesmith, served over stdio by ghdag.mcp.McpServer. |
| `issuesmith.merge` | Reusable merge helpers for issuesmith consumers (#4275). |
| `issuesmith.metrics_events` | Centralized metrics JSONL event writers (#4422). |
| `issuesmith.metrics_leadtime` | Aggregate lead-time and wait metrics from queue and execution logs. |
| `issuesmith.metrics_rework` | Aggregate rework metrics from paths.metrics and optional ghdag audit (#4431). |
| `issuesmith.milestone` | Milestone chain automation and SUB1 split-plan helpers (#4276). |
| `issuesmith.observe` | issuesmith.observe -- pipeline observation layer. |
| `issuesmith.observe.dag_state` | issuesmith.observe.dag_state — read DAG liveness from exec.jsonl and done/running markers. |
| `issuesmith.observe.events` | issuesmith.observe.events — typed observe event definitions. |
| `issuesmith.observe.jsonl` | Exec idempotency-key parsing for the observer. |
| `issuesmith.observe.main_health` | issuesmith.observe.main_health -- base-branch health check (#3664). |
| `issuesmith.observe.policy` | issuesmith.observe.policy — evaluate events into actions, execute actions. |
| `issuesmith.operations` | Operations table: CLI commands and whether each is offered over MCP. |
| `issuesmith.ops` | Operational scripts relocated from scripts/issuesmith-*.py. |
| `issuesmith.ops.dispatch` | issuesmith-dispatch.py — live re-render runner for shell dispatch bodies (#2595 / #2596). |
| `issuesmith.ops.doctor` | issuesmith doctor — requires_chain validation for StepConfig.requires / input_kind. |
| `issuesmith.ops.labels` | labels.py — phase/attention label projection and reconciliation (#3484 / #4807). |
| `issuesmith.ops.preflight` | **Runtime environment** health check to run before driving the issuesmith pipeline. |
| `issuesmith.ops.publish` | Deterministic publish helper for issuesmith P3 (#2742). |
| `issuesmith.ops.redo_check` | Ghdag redo helpers: environment, check steps, and result sections. |
| `issuesmith.ops.rehearse` | Rehearse check_of step flows against a temporary forge and worktree. |
| `issuesmith.ops.version_bump` | Deterministic pyproject.toml version bump for issuesmith publish (#2766). |
| `issuesmith.pins` | Pin version reading from pyproject.toml text. |
| `issuesmith.pipeline_comments` | Pipeline comment filter for issuesmith. |
| `issuesmith.pr_scope` | PR diff scope gate — allow_paths / forbidden_pr_paths check (#3178). |
| `issuesmith.preconditions` | Config-driven phase advance predicates (#4790). |
| `issuesmith.preexisting_failures` | Stdout blocks and JSONL records for tests failing on the base branch. |
| `issuesmith.projection` | Pure label projection: issue state -> managed label set (#4807). |
| `issuesmith.queue` | issuesmith queue CLI — enqueue, triage, dispatch. |
| `issuesmith.queue_store` | issuesmith queue store — JSONL requests, state, and exclusive lock. |
| `issuesmith.queue_decision` | Deterministic gates and ordering for issuesmith queue. |
| `issuesmith.quota_gate` | GitHub API rate-limit brake (#3769). |
| `issuesmith.recovery` | issuesmith recovery — plan recover vs redispatch and execute operator commands (#2865). |
| `issuesmith.repair` | Requires evaluation and repair orchestration for completed steps (#3626). |
| `issuesmith.resume` | Central resume entry point (#3509). |
| `issuesmith.rule_ids` | Normalize legacy host rule ids to concept names (#6125). |
| `issuesmith.schemas` | Bundled JSON Schemas for issuesmith configuration files. |
| `issuesmith.scope_gate` | Reusable allow_paths scope measurement for issuesmith consumers. |
| `issuesmith.step_tier` | Declarative step tier: design_doc (issue body) or pr_diff (PR metrics). |
| `issuesmith.step_verify` | Declarative step verify: design_doc checks via shared B1 gate bundle. |
| `issuesmith.target_checks` | Load target-repo lint/test commands from ``.issuesmith/checks.yaml`` (#8228). |
| `issuesmith.targets` | targets.py — multi-target Issue model (#2866). |
| `issuesmith.task_failure` | Machine-readable task failure records in Issue comments. |
| `issuesmith.verbs` | issuesmith.verbs — public verb API extracted from step implementations. |
| `issuesmith.verbs.children` | Child-issue verbs — split plan, create, validate, allow_paths widen. |
| `issuesmith.verbs.finalize` | cleanup_worktrees / cleanup_branches / close_issue / merge result verbs. |
| `issuesmith.verbs.merge` | find_pr / merge_state / merge_pr verbs — public extraction from issuesmith.merge. |
| `issuesmith.verbs.publish` | publish_branch verb — public extraction from ops.publish. |
| `issuesmith.verbs.worktree` | prepare_worktree verb — public worktree orchestration. |
| `issuesmith.worktree` | Reusable git worktree helpers for issuesmith consumers (#4274). |

## Gates

Gate ids in `GATE_REGISTRY` (usable in `steps.*.requires`). `input_kind` is the step `input_kind` the gate expects. `pre_llm` gates run before the LLM in `engine run-guarded --requires-step`. Non-repairable violations raise an andon or block without a repair loop.

| id | input_kind | pre_llm | repairable | Responsibility |
|---|---|---|---|---|
| `ac_complete` | issue | no | yes | M2 merge readiness rules |
| `ac_contract` | worktree | no | yes | Enforce acceptance-contract `paths_must_exist` / `paths_must_not_exist` / `greps_must_be_empty` on the worktree |
| `ac_format` | issue | no | yes | Acceptance-criteria YAML format in the Issue body |
| `allow_paths_forbidden` | issue | yes | no | allow_paths / host_allow_paths overlap with `forbidden_pr_paths` (no repair loop) |
| `base_freshness` | worktree | yes | yes | Worktree includes the configured base branch; auto-fix rebases onto it (merge commits dropped, uncommitted changes kept); conflicts and rebase failures raise an andon |
| `change_table_scope` | issue | no | yes | Change-table paths (target / host rows) stay within allow_paths / host_allow_paths |
| `deps` | issue | no | yes | Declared Issue dependencies are satisfied |
| `deps_format` | issue | no | yes | Dependencies section lists `#N` refs in table/list form, not prose-only |
| `design_lint` | issue | no | yes | CP1 design rules |
| `external_leak` | worktree | no | yes | Secret patterns (GitHub token `ghp_`, AWS access key id `AKIA`, `sk-` API key) in changed files |
| `lint` | worktree | no | yes | Lint command from the target repo declaration (`.issuesmith/checks.yaml` or skip when absent) |
| `migration_plan` | issue | no | yes | Migration plan rules for B1 |
| `milestone_consistency` | issue | no | yes | Split plan present without the `scope:milestone` label |
| `milestone_subdesign` | issue | no | yes | Milestone sub-design blocks, dependency inference and fixes |
| `pin_bump` | issue | no | yes | Reject dependency pin changes in feature Issues |
| `pr_scope` | worktree | no | yes | PR diff paths stay within allow_paths (plus derived test paths) |
| `publish_diff` | worktree | no | yes | `pyproject.toml` version-line changes and exact version asserts under `tests/` in the branch diff (same checks as publish) |
| `scope` | worktree | no | yes | Changed files stay within allow_paths |
| `scope_breadth` | issue | yes | no | P0 allow_paths breadth; oversized scope must split (no repair loop) |
| `scope_coupling` | issue | no | yes | Caller / test coupling and deletion-reference rules |
| `scope_size` | issue | no | yes | B1 Issue size limits and sub-plan promotion (`split: atomic` skips promotion) |
| `tests` | worktree | no | yes | Test command from the target repo declaration (`.issuesmith/checks.yaml` or skip when absent) |

`review` is bound to `steps.<id>.review` (`STEP_BOUND_GATES`) and is not a `GATE_REGISTRY` key. Hosts may also reference `module.path:attr` gates.

## Configuration

### Config file resolution

`get_config()` loads the configuration once per process (`reset_config_cache()` clears it). `load_config(path)` looks for the file in this order:

1. the `path` argument
2. `ISSUESMITH_CONFIG`
3. `issuesmith.yaml` in the current directory or a parent
4. `issuesmith.yaml` at the root of the issuesmith source checkout

An explicit `path` or `ISSUESMITH_CONFIG` that names a missing file raises `ConfigError` with code `NOT_FOUND`. When discovery finds no file, the configuration is empty, which fails validation because `repo` and `phases` are required. Relative paths in the file resolve against the directory that holds it. `python3 -m issuesmith config schema` prints the JSON Schema for the resolved shape (`issuesmith-config`).

### Target repo checks (`.issuesmith/checks.yaml`)

The issuesmith repository declares lint and test commands under `.issuesmith/checks.yaml` (`setup`, `lint`, `test`, optional `version`). Worktree gates `lint` and `tests` run those commands when the file exists; when it is missing, the gates are skipped. Host clones of other targets supply their own `.issuesmith/checks.yaml` beside the code they gate.

### Environment variables

| Name | Default | Description |
|---|---|---|
| `ISSUESMITH_CONFIG` | (unset) | Path to `issuesmith.yaml` |
| `ISSUESMITH_CALLER_STEP` | (unset) | Set for the duration of `dispatch` to the dispatched step id; `ensure_base_included` reads it when reconciling the base branch |
| `ISSUESMITH_READ_ONLY` | (unset) | When set, only read-only CLI fragments are allowed (`andon list`, `queue status`, …); other commands exit with `READ_ONLY` |
| `ISSUESMITH_TIMEOUT_SEC` | (unset) | LLM run timeout used when the engine state has no `timeout_sec` for the role; falls back to `engines.<role>.timeout_sec` |
| `ISSUESMITH_REPAIR_ACTIVE` | (unset) | Set internally during a repair run to stop nested repairs |
| `ISSUESMITH_ANDON_ID` | (set for `andon.on_raise`) | Andon id; set by issuesmith for the `andon.on_raise` command |
| `ISSUESMITH_ANDON_ISSUE` | (set for `andon.on_raise`) | Issue number of the andon; set by issuesmith for the `andon.on_raise` command |
| `GHDAG_TASK_UUID` | (set by ghdag) | Current DAG task UUID, recorded as `parent_uuid` in metrics and dispatch |
| `GHDAG_REDO_ATTEMPT` | (set by ghdag) | Redo attempt number; internal |
| `GHDAG_REDO_REASON_PATH` | (set by ghdag) | Path to the redo reason file; internal |
| `GHDAG_REDO_PREVIOUS_RESULT` | (set by ghdag) | Path to the previous attempt's result; internal |

The names are listed in `issuesmith.env.ENV_VARS`; a test keeps this table in sync.

`ISSUESMITH_ENGINE_WAIT_POLL_SEC`, `ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC`, `ISSUESMITH_ENGINE_WAIT_MAX_SEC`, `ISSUESMITH_FETCH_LOCK_WAIT`, `ISSUESMITH_FETCH_TIMEOUT_SEC` and `ISSUESMITH_PYTEST_TIMEOUT_SEC` were removed; setting any of them makes configuration loading raise `ConfigError`.

### `issuesmith.yaml` keys

| Key | Default | Description |
|---|---|---|
| `repo` | (required) | Host repository `owner/name` |
| `phases` | (required) | Phase list (see below); there are no built-in phases |
| `label_namespace` | `issuesmith` | Managed label prefix |
| `timezone` | `UTC` | IANA timezone for reports and `--since` |
| `supported_repos` | `[]` | Repositories allowed as cross-repo targets |
| `host_is_repo_checkout` | `true` | Whether the config directory is a checkout of the issue repository. When false, issues targeting that repository (or with no target_repo) use the clone under paths.external_dir like other targets, and the repository must be listed in supported_repos |
| `paths` | see below | Queue, state, metrics, worktree, template and ledger paths |
| `engines.<role>` | see below | Per role (`design`, `implementation`): `heavy`, optional `light`, `timeout_sec` |
| `concurrency` | `default: 1` | `default`, `per_engine`, `max_dispatch_per_tick` (`1`: requests started per queue tick; each engine still stops at its `per_engine` limit) |
| `milestone_chain` | `enabled: false`, `mode: auto` | `enabled`, `mode` (`auto` or `manual`), `child_priority` (`normal`), `auto_develop` (`true`); `milestone_label`, a split phase and either `enabled: true` or `mode: manual` must be set together |
| `steps.<id>` | `p1` with `andon_when` | Per-step settings (see below) |
| `label_write_guard` | `warn` | `warn` or `enforce`: warn about or block label writes from steps |
| `merge_method` | `merge` | `merge`, `squash` or `rebase`: how the merge step merges pull requests |
| `forbidden_pr_paths` | `jobs/**`, `logs/**`, `.sessions/**`, `*.jsonl`, `*.pid`, `*.lock` | Paths a PR may not touch |
| `forbidden_pr_paths_except` | `[]` | Glob patterns exempt from `forbidden_pr_paths` (they must still match allow_paths); `tests/**/fixtures/**` is always exempt |
| `terminal_labels` | `[]` | Labels that mark a finished Issue |
| `terminal_without_merge` | `[]` | Labels that mark an Issue finished without a merge (names without `:` get the `label_namespace` prefix) |
| `scope_gate` | `enabled: true` | P0 allow_paths size: `max_files` (`80`), `max_lines` (`20000`), `hard_max_files` (`200`) |
| `scope_coupling` | `enabled: true` | `search_dirs` (`[tests, src]`) |
| `scope_size` | (unset) | B1 Issue size: `max_files` (`8`), `max_concerns` (`4`) |
| `version` | `policy: auto` | Publish bump policy: `auto`, `none`, or `pyproject` |
| `path_env_prefixes` | `[]` | Extra directory prefixes prepended to `PATH` when resolving launcher commands relative to the config file |
| `target_remotes` | `{}` | Map `supported_repos` entries to non-GitHub clone URLs (also used for merge-without-pr targets) |
| `metrics` | `done_step: merge` | Rework metrics: `done_step`, `repair_templates`, `cause_targets`; the bundled develop line sets `done_step` to its last step (`merge`) |
| `derived_allow` | `ledger_globs: [tests/conventions/known_*.txt]` | Let repair (and impl ahead of repair) edit tests outside allow_paths when they reference in-scope changes, or shrink matching ledgers; newly failing tests still extend the set via TestsGate, including repository `.md` files those tests name in source (`[]` turns ledger derivation off) |
| `observe` | see below | Observe thresholds and `main_health` |
| `api_brake` | `enabled: false` | GitHub API brake: `min_remaining` (`800`) |
| `andon.auto_answer` | `[]` | Auto-answer rules: `name` (unique), `match` (non-empty; key `rule_id`), `action`, `max_per_issue` (`1`), `max_files` (`5`, used only by `widen_repair_candidates`). Action `widen_repair_candidates` answers `widen:<files>` from `facts.repair_widen_candidates` (set on every `repair.gave_up` andon); it refuses the whole list (no answer, `auto_answer_refused` escalation with a `reason`) when the list is missing, empty, longer than `max_files`, or has an absolute, `..`, comma, directory, wildcard or `.md` entry |
| `andon.agent_answer.after_issue_edit` | `false` | For `issue_design` andons, allow one agent `resume_from_<step>` answer when the Issue body was edited after the andon was raised (requires a forge with GraphQL) |
| `andon.on_raise` | `[]` | Command (argument vector, no shell) started once, detached, after an andon is posted, labeled and recorded; gets `ISSUESMITH_ANDON_ID` and `ISSUESMITH_ANDON_ISSUE`; exit status is not observed |
| `language_pack` | (unset: `EN`) | Path to a language pack YAML (see [Language packs](#language-packs)) |
| `pin_packages` | `[]` | Package names the `pin_bump` gate watches for pin changes in feature Issues; empty watches none |

`metrics`, `derived_allow`, `steps.*.repair` and `steps.*.review` reject unknown keys. `scope_coupling.ignore_symbols` is no longer supported and raises `ConfigError`.

#### `engines.<role>` fields

| Field | Default (`design` / `implementation`) | Description |
|---|---|---|
| `heavy` | `[[claude, claude-opus-4-6], [codex, gpt-5.6-sol]]` / `[[claude, claude-sonnet-4-6], [cursor, auto]]` | Ordered `[engine, model]` pairs for the heavy tier (state selection is tried first, then the rest in list order) |
| `light` | `[[claude, claude-sonnet-4-6], [codex, gpt-5.5]]` / omitted | Optional light-tier route; omitted means the heavy route is used for light tier |
| `timeout_sec` | `1800` / `3600` | LLM run timeout |

#### `phases[]` fields

| Field | Default | Description |
|---|---|---|
| `name` | (required) | Phase name; labels are `<namespace>:<name>-ready` / `-running` / `-done` |
| `role` | (required) | `design` or `implementation` (at most one design phase) |
| `entry_step` | (required) | Step id that starts the phase |
| `handler` | (required) | Workflow handler name |
| `preconditions` | `[]` | Labels required before the phase can start (names without `:` get the namespace prefix) |
| `excludes` | `[]` | Labels that block the phase |
| `writes_files` | `true` | Whether the phase writes files |
| `advance_when` | `[]` | Predicates from `PRECONDITION_REGISTRY` or `module.path:attr` references |
| `steps` | `[]` | Step ids in run order; empty means `[entry_step]`. A step may belong to one phase only |
| `then` | (unset) | Phase started for the Issue when this phase finishes successfully, if the Issue passes that phase's `preconditions`, `excludes` and `advance_when`; otherwise the phase ends with `-done`. Must name another declared phase |

#### `steps.<id>` fields

| Field | Default | Description |
|---|---|---|
| `module` | `""` | Python module implementing the step; empty means an LLM step run through `engine run-guarded` |
| `template` | (unset) | Template path for LLM steps |
| `requires` | `[]` | Gate ids (or `module.path:attr`) evaluated after the step |
| `recheck` | `[]` | Gate ids to re-run after repair before accepting the step result |
| `input_kind` | `issue` | `issue`, `worktree` or `artifact` |
| `accepts` | `[]` | Accepted artifact kinds |
| `andon_when` | `[]` (`p1`: `external_leak.target_unknown`) | Violation ids that raise an andon instead of a repair |
| `repair.max` | `3` | Repair attempts for blocking violations (`0` disables repair) |
| `repair.push` | `false` | Push the branch after a repair |
| `tier` | (unset) | Tier selection for `issuesmith tier <id>`: `kind: design_doc` (issue body) or `pr_diff` (`light_max_diff_lines`, default `200`). For the `review` gate, `pr_diff` selects the engine tier from PR diff lines and unchecked AC count; otherwise the gate uses the step’s default engine tier |
| `verify` | (unset) | When set to `design_doc`, `issuesmith verify <id>` runs the design-doc gate bundle (`VERIFY_RECOVERY:` markers) |
| `review` | (unset) | Required when `requires` or `accepts` lists `review`: `role`, `template`, `success_status`, `failure_status` (required), `optional_variables` (template variables that may be omitted) |

#### `paths` keys

Relative to the config file directory: `queue` `jobs/issuesmith-queue.jsonl`, `queue_state` `logs/issuesmith-queue-state.json`, `queue_lock` `logs/issuesmith-queue.lock`, `seed` `configs/night-queue.yaml`, `night_state` `logs/night-queue-state.json`, `exec_jsonl` `jobs/exec.jsonl`, `done_dir` `jobs/done`, `quota_state` `jobs/quota-gate.json`, `metrics` `jobs/metrics.jsonl`, `worktrees_dir` `.claude/worktrees`, `external_dir` `.claude/external`, `workflow` `workflows/issuesmith.yml`, `template_dir` `workflows/issuesmith`, `engine_state` `.pipeline-state/issuesmith-engine.yml`, `agent_skills` `~/.agents/skills` (the skills directory that `doctor` checks; `~` expands to the home directory), `lanes` (unset; the ledger read by the `lanes` command), `concurrency` (unset; a file whose `default` / `per_engine` / `max_dispatch_per_tick` override the `concurrency` section, per engine for `per_engine`; a missing file is ignored). Setting `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH`, or `AGENT_SKILLS_DIR` raises `ConfigError`. A `.issuesmith-engine` file in the config directory is no longer read and raises `ConfigError`; delete it and set the roles with `engine switch`.

#### `observe` keys

`stall_minutes` `120`, `task_timeout_minutes` `90`, `systemic_min_issues` `2`, `systemic_window_minutes` `60`, `forge_max_consecutive_errors` `3`, `max_api_calls` `8`, `workflows` (`[]`). `workflows` lists non-issuesmith ghdag workflows to watch for `dag_terminated`: each entry needs `name` (workflow id) and optional `label_namespace` (defaults to `name`; used for running-label and andon namespacing). Entries whose `name` equals the host `label_namespace` are ignored; duplicate names raise `ConfigError`. `observe.main_health` is off when unset; it takes `worktree` and `command` (both required), `base_branch` (`main`), `timeout_seconds` (`1800`), and `halt_on_red` (`true`). When the worktree path is missing, issuesmith creates a detached worktree from `repo_root` before running the command. The check writes full command output to `issuesmith-main-health.log` and persists `output_tail` in state when status is red. When `halt_on_red` is `false`, main red still raises the `main_red` andon but does not halt `phase:develop`, and clears an existing halt raised by `main_red`.

### Language packs

A language pack holds the words issuesmith uses to read Issue bodies and the text it posts to GitHub (Issue comments, andon summaries, PR titles). The package ships one pack, `issuesmith.language.EN`, which is used when `language_pack` is not set. A host that writes Issues in another language sets:

```yaml
language_pack: configs/issuesmith-lang.xx.yaml
```

The pack file is a YAML mapping keyed by `LanguagePack` field names. Fields the pack omits, and keys it omits from `sections` and `messages`, fall back to `EN`. Unknown keys, wrong types and wrong list lengths raise `ConfigError`. The resolved pack is `get_config().language`.

| Field | Type | `EN` value |
|---|---|---|
| `sections` | mapping | H2 headings keyed `acceptance_criteria`, `migration`, `migration_state_survey`, `sub_plan`, `design`, `background`, `dependencies`, `impact_survey`, `milestone`, `changed_files` |
| `sub_design_subsections` | list of 4 | `Scope`, `Design Policy`, `Changed Files`, `Acceptance Criteria` |
| `sub_header_prefix` | string | `Sub` (header `#### Sub<N>:`) |
| `sub_plan_columns` | list of 5 | `#`, `Title`, `Target repo`, `Content`, `Depends on` |
| `change_table_columns` | list of 4 | `Repository`, `File path`, `Change type`, `Description` |
| `no_deps_word` | string | `none` |
| `delete_words` | list | `delete` |
| `new_words` | list | `new`, `add` |
| `removal_words` | list | `delete`, `remove`, `replace`, `substitute`, `deprecate` |
| `placeholder_words` | list | `TBD`, `TODO`, `FIXME`, `XXX`, `placeholder` |
| `vague_ac_words` | list | `works correctly`, `properly`, `without problems`, `as needed` |
| `derived_from_phrase` | string | `derived` |
| `parent_issue_label` | string | `Parent issue` |
| `dependencies_table_header` | string | `\| # \| Dependency \| State \|` |
| `out_of_scope_heading` | string | `Out of Scope` |
| `order_after_words` | list | `after`, `once`, `depends on` |
| `messages` | mapping | GitHub-posted text keyed `<module>.<id>` (`str.format` templates); copy the keys from `EN.messages` |

Logs, exception messages, CLI help and violation text stay English and are not part of a pack.

## Error Reference

### CLI error codes

Codes and exit statuses from `issuesmith.cli_errors.ERROR_EXIT`: usage mistakes exit **2**, failures exit **1**. Runtime failures raised as `IssuesmithError` use the same `code` values where applicable. `GhdagError` failures from upstream keep ghdag's own `code`, and `fail()` exits **1** for any code not in `ERROR_EXIT`.

| Code | Exit | When |
|---|---|---|
| `UNKNOWN_COMMAND` | 2 | Unknown command or subcommand name |
| `UNKNOWN_ARGUMENT` | 2 | Undeclared option or extra positional argument |
| `MISSING_ARGUMENT` | 2 | Required argument missing (including omitted subcommand) |
| `INVALID_VALUE` | 2 | Value shape is wrong (for example a non-integer Issue number) |
| `NOT_FOUND` | 1 | Named object does not exist (andon, body file, config file, queue entry, …) |
| `CONFIG_ERROR` | 1 | Resolved configuration fails validation |
| `CONFIG_UNKNOWN_GATE` | 1 | Configuration names a gate that is not registered |
| `CONFIG_UNKNOWN_KEY` | 1 | Unknown key in a strict config section |
| `FAILED` | 1 | External failure (for example forge API error) |
| `CONFLICT` | 1 | Target exists but the operation is not allowed in the current state |
| `READ_ONLY` | 1 | `ISSUESMITH_READ_ONLY` is set and the command is not read-only |

### Exception types

| Type | Module | Base | Code | Exit | Raised when |
|---|---|---|---|---|---|
| `AcContractError` | `issuesmith.ac_contract` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | The acceptance-criteria YAML contract exists but cannot be parsed as a mapping |
| `AutoFixIncomplete` | `issuesmith.repair` | `IssuesmithError, Exception` | `FAILED` | 1 | A gate's `fix()` ran but violations remain |
| `ChildPlanError` | `issuesmith.verbs.children` | `IssuesmithError, RuntimeError` | `INVALID_VALUE` | 2 | Child-plan validation or creation failed with structured violations |
| `CommandStartError` | `issuesmith.gates.command` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | The configured lint/tests command or `python_bin_command` launcher could not be started |
| `ConfigError` | `issuesmith.config` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | 1 | Invalid `issuesmith.yaml` section, language pack, gate or predicate reference; missing `phases:` or `phases[].handler`; a step in two phases; `review` gate without `steps.<id>.review` |
| `ContextHookError` | `issuesmith.context_hook` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | Issue YAML metadata failed security validation before ghdag context-hook template expansion |
| `DerivedAllowPathsError` | `issuesmith.pr_scope` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | `derived_allow_paths_from_result` finds malformed entries |
| `GateBuildError` | `issuesmith.gates` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | 1 | A gate cannot be built from its `GateBuildContext` |
| `GateMaterializationError` | `issuesmith.ac_contract` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | The temporary `origin/<base>` worktree for gate checks could not be created |
| `GrepError` | `issuesmith.ac_contract` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | `git grep` for acceptance-contract `greps_must_be_empty` failed with a non-zero exit other than 1 (no matches) |
| `InvalidValueError` | `issuesmith.errors` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | User-facing input or CLI argument value is invalid; malformed metadata or acceptance criteria `targets` in an Issue body (`issuesmith.targets`) |
| `IssuesmithError` | `issuesmith.errors` | `GhdagError` | `FAILED` (default; a `code=` argument overrides it) | from `code` | CLI or runtime failure with a structured `code`, `message`, and optional `hint` |
| `LabelProjectionError` | `issuesmith.ops.labels` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | Label projection failed after `project_issue(..., raise_on_error=True)` |
| `LabelWriteForbidden` | `issuesmith.contract` | `IssuesmithError, RuntimeError` | `CONFLICT` | 1 | A step wrote labels while `label_write_guard` is `enforce` |
| `MainHealthError` | `issuesmith.observe.main_health` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | The base-branch health check could not run (git, worktree, timeout); state is not updated |
| `MergeStateTimeoutError` | `issuesmith.merge` | `IssuesmithError, Exception` | `FAILED` | 1 | The PR merge state did not settle before the timeout |
| `ProposalError` | `issuesmith.diagnose` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | The andon diagnosis proposal (LLM output) fails deterministic validation |
| `QueueValidationError` | `issuesmith.queue_store` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | Invalid queue request input |
| `RetrySignal` | `issuesmith.contract` | `RuntimeError` | - | - | Rate limit or quota pause: dispatch writes a `status: wait_quota` reply block and ghdag keeps the task pending; not a step failure |
| `SplitPlanError` | `issuesmith.milestone` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | The milestone split plan fails validation (carries `violations`) |
| `TargetChecksError` | `issuesmith.target_checks` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | 1 | `.issuesmith/checks.yaml` in the target repository is invalid |
| `TargetSetupError` | `issuesmith.target_checks` | `CommandStartError` | `FAILED` (inherited) | 1 | A declared setup command failed or its stamp file could not be resolved |
| `WorktreeError` | `issuesmith.worktree` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | Worktree preparation failed |

Constructors may pass `code=` to override the class-default `code` shown above (for example `CONFIG_UNKNOWN_GATE` on `ConfigError`).

`TemplateVariableError` (`ghdag.pipeline.order`) can propagate from `issuesmith.engine` when a template variable is missing.

## License

MIT (SPDX `MIT`). See [LICENSE](./LICENSE).
