# issuesmith

issuesmith implements an **agent-first software factory**: a production line that moves a GitHub Issue from design through implementation, inspection, and merge. Deterministic Python gates judge what an LLM changed; **andons** pause the line with typed questions when progress cannot continue; after an answer, runs resume toward merge.

The package bundles gates, a request queue with triage, lane planning, LLM role switching, label projection, andons, and the single CLI workflow templates call. [ghdag](https://github.com/sumipan/ghdag) runs DAGs, polls labels, and advances phases. issuesmith is not a scheduler and does not call an LLM API: LLM steps run through engine CLIs (`claude`, `codex`, `cursor`) that ghdag dispatches. The wheel ships a reference develop line (`issuesmith.lines.develop`) that `config extract-line` writes to disk.

## Status

![stability](https://img.shields.io/badge/stability-pre--1.0-orange) [![version](https://img.shields.io/github/v/tag/sumipan/issuesmith?sort=semver&label=version)](https://github.com/sumipan/issuesmith/releases) ![ci](https://github.com/sumipan/issuesmith/actions/workflows/ci.yml/badge.svg?branch=main) ![python](https://img.shields.io/badge/python-%3E%3D3.14-blue) ![license](https://img.shields.io/badge/license-MIT-green)

issuesmith is pre-1.0. Public interfaces can change in any `0.Y.0` release. Breaking changes are listed in [CHANGELOG.md](./CHANGELOG.md).

To report a security vulnerability, see [SECURITY.md](./SECURITY.md).

## Installation

Replace `<tag>` with a tag from [GitHub releases](https://github.com/sumipan/issuesmith/releases). Install ghdag first (it is not on PyPI), then issuesmith:

```bash
pip install "ghdag @ git+https://github.com/sumipan/ghdag.git@v0.167.0"
pip install "issuesmith[ghdag] @ git+https://github.com/sumipan/issuesmith.git@<tag>"
```

| Item | Value |
|---|---|
| Python | `>=3.14` (tested on 3.14, 3.15) |
| Dependencies | `pyyaml`, `ruamel.yaml`, `packaging`, `python-dotenv` |
| `[ghdag]` extra | `ghdag>=0.167.0` |
| `[dev]` extra | `pytest>=7.0.0`, `pytest-timeout>=2.3.1`, `pytest-cov>=4.0.0`, `mypy>=1.10.0`, `ruff>=0.4.0`, `setuptools>=64`, `wheel`, `ghdag>=0.167.0`, `import-linter>=2.17` |
| Console script | `issuesmith` (`issuesmith.cli:main`) |

See [TESTING.md](./TESTING.md) for what tests should and should not pin.

## Quick Start

Work in an empty directory. This walkthrough uses the local forge, so it needs no GitHub token and no engine CLI:

```bash
export GHDAG_FORGE=local
export GHDAG_FORGE_ROOT="$PWD/forge"
python3 -m issuesmith config extract-line develop .
python3 -m issuesmith doctor
python3 -m issuesmith config show
python3 -m issuesmith queue status
python3 -m issuesmith andon list
python3 -m issuesmith observe --json
python3 -m issuesmith queue tick
```

`config extract-line` fails if its target files exist. It writes:

- `issuesmith.yaml`: eight steps (design, split, prepare, implement, verify, review, merge, repair) and three engine roles (design, implementation, review)
- `workflows/develop/workflow.yml`: the ghdag workflow with entry labels `issuesmith:design-ready`, `issuesmith:split-ready` and `issuesmith:develop-ready`
- `workflows/develop/templates/*.md` and `workflows/develop/prompts/*.md`: step shell templates and LLM orders

A real run needs:

- a GitHub token (`GITHUB_TOKEN` or `GH_TOKEN`) instead of the local forge, and the engine CLIs named in `engines`;
- the watcher and the runner, each in its own terminal (`mkdir -p jobs` first):

```bash
python3 -m ghdag watch workflows/develop --exec-jsonl jobs/exec.jsonl
```

```bash
python3 -m ghdag run jobs/exec.jsonl --hooks issuesmith.lines.develop.hooks
```

Custom steps are described in [Protocols and extension points](#protocols-and-extension-points). Agent entry points: [llms.txt](./llms.txt), `issuesmith mcp` ([MCP tools](#mcp-read-only-tools)), and the skills [file-issue](skills/file-issue/SKILL.md), [operate-line](skills/operate-line/SKILL.md) and [report-line](skills/report-line/SKILL.md).

## Concepts

| Term | Meaning |
|---|---|
| phase | A group of steps in the line config (`phases`); the design phase comes first. |
| step | One unit of work in a phase, such as `prepare`, `verify` or `review`; its gates are listed in `steps.<id>.requires`. |
| gate | A check registered in `GATE_REGISTRY` that a step must pass before the Issue moves on. |
| andon | A stop raised when the line cannot continue; answer it with `python3 -m issuesmith andon answer <id> <action>`. |
| queue | The list of Issues waiting to be dispatched, managed with `queue` subcommands. |
| lane | A named slot that limits how many Issues run at once, inspected with `lanes check`. |

- design: the Issue body holds the design and Acceptance Criteria; `scope:milestone` Issues stop at `prepare`.
- `prepare`: creates the worktree and branch, then runs the `prepare` gates; a stop raises an andon (see [Troubleshooting](#troubleshooting)).
- `implement`: the agent edits files inside `allow_paths`, which is re-read from the Issue body on every dispatch; `target_repo` and `base_branch` keep their first-dispatch values.
- `verify`: runs lint, tests and scope checks on the branch; failures are repaired up to `steps.verify.repair.max` times.
- `review`: the `review` gate checks the pull request.
- `merge`: the pull request is merged and the worktree and branch are cleaned up.

### Reference line gates by step

Gate ids for each step's `requires` list appear in the extracted `issuesmith.yaml`. Definitions are in [Gates](#gates).

| Step | `requires` gates |
|---|---|
| `prepare` | `deps`, `design_lint`, `ac_format`, `scope_coupling`, `allow_paths_forbidden`, `scope_breadth` |
| `verify` | `base_freshness`, `lint`, `tests`, `pr_scope`, `ac_contract` |
| `review` | `review` (bound gate; see [Gates](#gates)) |

## Configuration
### Config file resolution
`get_config()` loads the configuration once per process (`reset_config_cache()` clears it). `load_config(path)` looks for the file in this order: the `path` argument, `ISSUESMITH_CONFIG`, `issuesmith.yaml` in the current directory or a parent, then `issuesmith.yaml` at the root of the issuesmith source checkout. A named file that does not exist, or no file found at all, raises `ConfigError` with code `NOT_FOUND`. Relative paths in the file resolve against the directory that holds it. `python3 -m issuesmith config schema` prints the JSON Schema for the resolved shape (`issuesmith-config`). Target repositories may supply `.issuesmith/checks.yaml` (keys `setup`, `lint`, `test`, `version`); the `lint` and `tests` worktree gates run them when it exists and are skipped otherwise.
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

The names are listed in `issuesmith.env.ENV_VARS`; a test keeps this table in sync. The variables in `_REMOVED_ENV_VARS` (`config.py`) raise `ConfigError` when set.
### `issuesmith.yaml` keys
| Key | Default | Description |
|---|---|---|
| `repo` | (required) | Host repository `owner/name` |
| `phases` | (required) | Phase list (see `phases[]` fields); there are no built-in phases |
| `label_namespace`, `timezone` | `issuesmith`, `UTC` | Managed label prefix; IANA timezone for reports and `--since` |
| `supported_repos`, `host_is_repo_checkout` | `[]`, `true` | Repositories allowed as cross-repo targets; whether the config directory is a checkout of the issue repository. When false, issues targeting that repository (or with no target_repo) use the clone under `paths.external_dir`, and the repository must be listed in `supported_repos` |
| `paths` | see `paths` keys | Queue, state, metrics, worktree, template and ledger paths |
| `engines.<role>` | see `engines.<role>` fields | Per role: `heavy`, optional `light`, `timeout_sec` |
| `concurrency`, `line_configs` | `default: 1`; `{}` | `concurrency` keys: `default`, `per_engine` (`{}`), `max_dispatch_per_tick` (`1`: requests started per queue tick; each engine still stops at its `per_engine` limit). `line_configs` maps a workflow name to the path of that line's config file; each file must exist |
| `milestone_label`, `milestone_chain` | (unset); `enabled: false`, `mode: auto` | `milestone_label` marks split-parent Issues; set it together with a split phase and either `milestone_chain.enabled: true` or `mode: manual`. `milestone_chain` keys: `enabled`, `mode` (`auto` or `manual`), `child_priority` (`normal`; `high`, `low`), `auto_develop` (`true`) |
| `steps.<id>` | none (no built-in steps) | Per-step settings (see `steps.<id>` fields); `steps.*.repair` and `steps.*.review` reject unknown keys |
| `label_write_guard`, `merge_method` | `warn`, `merge` | `warn` or `enforce` for label writes from steps; `merge`, `squash` or `rebase` for how the merge step merges pull requests |
| `forbidden_pr_paths`, `forbidden_pr_paths_except` | `jobs/**`, `logs/**`, `.sessions/**`, `*.jsonl`, `*.pid`, `*.lock`; `[]` | Paths a PR may not touch; glob patterns exempt from that (they must still match allow_paths; `tests/**/fixtures/**` is always exempt) |
| `terminal_labels`, `terminal_without_merge` | `[]`, `[]` | Labels that mark a finished Issue; labels that mark one finished without a merge (names without `:` get the `label_namespace` prefix) |
| `scope_gate`, `scope_size` | `enabled: true`; `max_files: 8`, `max_concerns: 4` | `scope_gate` is the allow_paths size gate: `max_files` (`80`), `max_lines` (`20000`), `hard_max_files` (`200`). `scope_size` is the design-doc size check: `max_files`, `max_concerns` |
| `version`, `api_brake` | `policy: auto`; `enabled: false`, `min_remaining: 800` | Publish bump policy (`auto`, `none`, or `pyproject`); GitHub API brake |
| `path_env_prefixes`, `target_remotes` | `[]`, `{}` | Extra directory prefixes prepended to `PATH` when resolving launcher commands relative to the config file; map of `supported_repos` entries to non-GitHub clone URLs (also used for merge-without-pr targets) |
| `metrics` | `done_step` unset, `repair_templates: []`, `cause_targets: {}` | Rework metrics (rejects unknown keys); the bundled develop line sets `done_step` to its last step (`merge`) |
| `derived_allow` | `ledger_globs: [tests/conventions/known_*.txt]` | Rejects unknown keys. Let repair (and impl ahead of repair) edit tests outside allow_paths when they reference in-scope changes, or shrink matching ledgers; newly failing tests still extend the set via TestsGate, including repository `.md` files those tests name in source (`[]` turns ledger derivation off) |
| `observe` | see `observe` keys | Observe thresholds and `main_health` |
| `andon.auto_answer` | `[]` | Auto-answer rules: `name` (unique), `match` (non-empty; key `rule_id`), `action`, `max_per_issue` (`1`), `max_files` (`5`, used only by `widen_repair_candidates`). Action `widen_repair_candidates` answers `widen:<files>` from `facts.repair_widen_candidates` (set on every `repair.gave_up` andon); it refuses the whole list (no answer, `auto_answer_refused` escalation with a `reason`) when the list is missing, empty, longer than `max_files`, or has an absolute, `..`, comma, directory, wildcard or `.md` entry |
| `andon.diagnose` | `enabled: false`, `step: diagnose`, `handler: diagnose`, `reuse_days: 7`, `role: design`, `on_proposal: null` | Diagnosis run for andons; `on_proposal` is `module:function` or null |
| `andon.agent_answer.after_issue_edit` | `false` | For `issue_design` andons, allow one agent `resume_from_<step>` answer when the Issue body is edited after the andon is raised (requires a forge with GraphQL) |
| `andon.on_raise` | `[]` | Command (argument vector, no shell) started once, detached, after an andon is posted, labeled and recorded; gets `ISSUESMITH_ANDON_ID` and `ISSUESMITH_ANDON_ISSUE`; exit status is not observed |
| `language_pack`, `pin_packages` | (unset: `EN`), `[]` | Path to a language pack YAML (see [Language packs](#language-packs)); package names the `pin_bump` gate watches for pin changes in feature Issues (empty watches none) |
#### `engines.<role>` fields
`design` and `implementation` have built-in defaults: `design` has `heavy` `[[claude, claude-opus-4-6], [codex, gpt-5.6-sol]]`, `light` `[[claude, claude-sonnet-4-6], [codex, gpt-5.5]]`, `timeout_sec` `1800`; `implementation` has `heavy` `[[claude, claude-sonnet-4-6], [cursor, auto]]`, no `light`, `timeout_sec` `3600`. Any other role name may be declared; the starter config adds `review`. `heavy` and `light` are ordered `[engine, model]` pairs (state selection is tried first, then the rest in list order); without `light` the heavy route serves the light tier.
#### `phases[]` fields
| Field | Default | Description |
|---|---|---|
| `name` | (required) | Phase name; labels are `<namespace>:<name>-ready` / `-running` / `-done` |
| `role` | (required) | `design` or `implementation` (at most one design phase) |
| `entry_step` | (required) | Step id that starts the phase |
| `handler` | (required) | Workflow handler name |
| `preconditions`, `excludes` | `[]`, `[]` | Labels required before the phase can start; labels that block it (names without `:` get the namespace prefix) |
| `repos` | `[]` | Target repositories the phase runs for; empty means every target, others pass through to the next phase |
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
| `input_kind`, `accepts` | `issue`, `[]` | `issue`, `worktree` or `artifact`; accepted artifact kinds |
| `andon_when` | `[]` | Violation ids that raise an andon instead of a repair |
| `check_of` | (unset) | Id of the step this step checks; the step is evaluated once and either rejects for a ghdag redo or raises an andon |
| `conflict`, `redo_on_conflict` | (unset) | `conflict: reject` makes the merge step reject the result on a redoable conflict so ghdag redoes it; `redo_on_conflict` is the step id the merge step redoes instead; the two cannot be combined |
| `repair.max`, `repair.push` | `3`, `false` | Repair attempts for blocking violations (`0` disables repair); push the branch after a repair |
| `tier` | (unset) | Tier selection for `issuesmith tier <id>`: `kind: design_doc` (issue body) or `pr_diff` (`light_max_diff_lines`, default `200`). For the `review` gate, `pr_diff` selects the engine tier from PR diff lines and unchecked AC count; otherwise the gate uses the step’s default engine tier |
| `verify`, `recover_template` | (unset) | `verify: design_doc` makes `issuesmith verify <id>` run the design-doc gate bundle (`VERIFY_RECOVERY:` markers); `recover_template` is the template under `paths.template_dir` that the design step runs to recover after a failed verify (up to 2 loops) |
| `review` | (unset) | Required when `requires` or `accepts` lists `review`: `role`, `template`, `success_status`, `failure_status` (required), `optional_variables` (template variables that may be omitted) |

#### `paths` keys
| Key | Default | Description |
|---|---|---|
| `queue` | `jobs/issuesmith-queue.jsonl` | Queue file |
| `queue_state` | `logs/issuesmith-queue-state.json` | Queue state |
| `queue_lock` | `logs/issuesmith-queue.lock` | Queue lock |
| `seed` | `configs/night-queue.yaml` | Night-queue seed file |
| `night_state` | `logs/night-queue-state.json` | Night-queue state |
| `exec_jsonl` | `jobs/exec.jsonl` | Exec log |
| `done_dir` | `jobs/done` | Finished job records |
| `quota_state` | `jobs/quota-gate.json` | Quota gate state |
| `metrics` | `jobs/metrics.jsonl` | Metrics log |
| `worktrees_dir` | `.claude/worktrees` | Worktree root |
| `external_dir` | `.claude/external` | Clones of external target repositories |
| `workflow` | `workflows/issuesmith/workflow.yml` | Workflow file |
| `template_dir` | `workflows/issuesmith` | Step template directory |
| `engine_state` | `.pipeline-state/issuesmith-engine.yml` | Engine selection state |
| `agent_skills` | `~/.agents/skills` | Skills directory that `doctor` checks; `~` expands to the home directory |
| `lanes` | (unset) | Ledger read by the `lanes` command |
| `concurrency` | (unset) | File whose `default` / `per_engine` / `max_dispatch_per_tick` override the `concurrency` section, per engine for `per_engine`; a missing file is ignored |

The environment variables `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH` and `AGENT_SKILLS_DIR` are rejected; set the matching `paths` keys instead. A `.issuesmith-engine` file is not read; the engine choice lives in `paths.engine_state`.
#### `observe` keys
| Key | Default | Description |
|---|---|---|
| `stall_minutes`, `task_timeout_minutes` | `120`, `90` | Minutes without progress before an Issue counts as stalled; minutes before a task counts as timed out |
| `systemic_min_issues`, `systemic_window_minutes` | `2`, `60` | Issues that must fail the same way within the window (minutes) to count as a systemic failure |
| `forge_max_consecutive_errors`, `max_api_calls` | `3`, `8` | Consecutive forge errors before the forge counts as unavailable; API calls per observe run |
| `main_health` | (unset: off) | Required `worktree` and `command`; `base_branch` (`main`), `timeout_seconds` (`1800`), `halt_on_red` (`true`). A missing worktree is created detached from `repo_root`. Full output goes to `issuesmith-main-health.log`; a red status keeps `output_tail` in state. With `halt_on_red: false`, a red main still raises the `main_red` andon but does not halt `phase:develop`, and clears a halt raised by `main_red` |
| `workflows` | `[]` | Non-issuesmith ghdag workflows watched for `dag_terminated`: `name` (workflow id) and optional `label_namespace` (defaults to `name`). Entries named like the host `label_namespace` are ignored; duplicate names raise `ConfigError` |

## CLI Reference

Run a command as `python3 -m issuesmith <command>` or through the `issuesmith` console script. Top-level commands are exactly the keys of `issuesmith.cli._HANDLERS`. With no arguments, `issuesmith` prints a hint listing command names and exits with a usage error.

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
| `tick --all` | One pass over the current line and every `line_configs` line: queue tick, observe --apply, andon auto-answer --apply, lanes check --apply (when `paths.lanes` is set) and main-health, each in a child process |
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

A `module.path:attr` reference loads an external gate.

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
| `ProposalError` | `issuesmith.diagnose` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | The andon diagnosis proposal (LLM output) fails deterministic validation |
| `QueueValidationError` | `issuesmith.queue_store` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | Invalid queue request input |
| `QueueStateBrokenError` | `issuesmith.queue_store` | `ConfigError` | `CONFIG_ERROR` | 1 | The queue state file exists but cannot be read, is not UTF-8, is not JSON, or its top level is not an object; the file is not rewritten |
| `QueueStateLegacyError` | `issuesmith.queue_store` | `ConfigError` | `CONFIG_ERROR` | 1 | Legacy `halt*` keys in the queue state file |
| `RetrySignal` | `issuesmith.contract` | `RuntimeError` | - | - | Rate limit or quota pause: dispatch writes a `status: wait_quota` reply block and ghdag keeps the task pending; not a step failure |
| `SplitPlanError` | `issuesmith.milestone` | `IssuesmithError, ValueError` | `INVALID_VALUE` | 2 | The milestone split plan fails validation (carries `violations`) |
| `TargetChecksError` | `issuesmith.target_checks` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | 1 | `.issuesmith/checks.yaml` in the target repository is invalid |
| `TargetSetupError` | `issuesmith.target_checks` | `CommandStartError` | `FAILED` (inherited) | 1 | A declared setup command failed or its stamp file could not be resolved |
| `WorktreeError` | `issuesmith.worktree` | `IssuesmithError, RuntimeError` | `FAILED` | 1 | Worktree preparation failed |

Constructors may pass `code=` to override the class-default `code` shown above (for example `CONFIG_UNKNOWN_GATE` on `ConfigError`).

`TemplateVariableError` (`ghdag.pipeline.order`) can propagate from `issuesmith.engine` when a template variable is missing.

### Output contract

Commands routed through `issuesmith.cli` print usage errors to **stderr** in a machine-readable form:

- The first line is `error[<CODE>]: <message>` where `<CODE>` is one of the [CLI error codes](#cli-error-codes), or a ghdag error code for upstream `GhdagError` failures.
- When a fix is obvious, following lines use `hint: <text>` (for example a list of valid commands or options).
- Invalid user input must not print a Python traceback.
- `issuesmith --help` / `issuesmith -h` prints `_USAGE` on stdout and exits **0**. `issuesmith` with no arguments fails with `error[MISSING_ARGUMENT]` and a `hint:` listing the commands (exit **2**).

`IssuesmithError` (`issuesmith.errors`) carries a `code` from the same vocabulary; handlers map it through `fail()` so stderr matches the [CLI error codes](#cli-error-codes) table. `GhdagError` failures that reach `issuesmith.cli.main` use the same `error[<CODE>]:` / `hint:` / `--json` shape with ghdag's own `code`.

Module-level parsers under `issuesmith.cli` and dedicated modules (`queue`, `engine`, `metrics rework`, `metrics leadtime`, `publish`, `version-bump`, `labels`, `andon`, `config`, `lanes`, `observe`, `doctor`, …) use this contract on usage mistakes. `gh` runs its own ready-label and `--repo` checks through the contract, then forwards everything else to `ghdag.github_cli`, whose usage errors keep ghdag's stderr shapes. When `ISSUESMITH_READ_ONLY` is set, disallowed commands fail with `error[READ_ONLY]` (exit **1**).

#### Pipeline status (ghdag reply blocks)

LLM steps, `engine run-guarded`, `engine run-verified`, and workflow `dispatch` finish **stdout** with one top-level ghdag reply block (fenced `ghdag` code) instead of a bare `PIPELINE_STATUS:` line. Success and failure use `status: ok` / `status: failed` with `code:` (for example `IMPL_DONE`, `CP2_FAIL`); quota pauses use `status: wait_quota` with `engines:` and optional `after:`.

#### `--json` commands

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

## Extending

### Protocols and extension points

- `steps.<id>.module` names a host-side Python module that implements `run(ctx: StepContext, step: StepConfig) -> StepResult` (types in `issuesmith.contract`). When `module` is omitted, the step is an LLM step executed via `engine run-guarded`.
- `steps.*.requires` may reference a host gate as `module.path:attr` where `attr` is a public `issuesmith.gates.GateEntry`. `GateEntry.build(GateBuildContext)` returns a `RequiresGate` whose `check(body: str, labels: list[str]) -> list` reports violations.
- `phases[].advance_when` and `steps.*.requires` accept `module.path:attr` references, so a host can add predicates and gates without changing issuesmith.
- Language packs replace the Issue-body vocabulary and posted text (see [Language packs](#language-packs)).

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

## Architecture

ghdag's `WorkflowDispatcher` drives workflow timing: label polling, DAG edges, and idempotent phase transitions. issuesmith supplies gates, step helpers, and CLIs that shell templates invoke. A phase advances when its `preconditions` labels are present, `excludes` labels are absent, and every `advance_when` predicate passes. After a step completes, `requires` gates run; auto-fixable violations are repaired in place, while others trigger `steps.*.repair` or an andon (`steps.*.andon_when`). Step label writes go through `forge_guard`; `projection` derives managed labels written only by `ops/labels.project_issue`.

| Module | Role |
|---|---|
| `issuesmith` | issuesmith — tools for ghdag workflows |
| `issuesmith.__main__` | Entry point for ``python3 -m issuesmith``. |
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
| `issuesmith.gitcmd` | Run git in a worktree and return the completed process without raising. |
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

## Troubleshooting

| Symptom | Cause | Command to run |
|---|---|---|
| `non-repairable gate violation in step prepare` (`design_lint`, `ac_format`, `scope_breadth`, …) | The Issue text breaks a `prepare` gate; these are not repaired automatically | Fix the Issue body, then `python3 -m issuesmith andon answer <id> resume` |
| `pr_scope` andon on `verify` | The change touches files outside `allow_paths` | `python3 -m issuesmith andon answer <id> widen:<files>`, or edit `allow_paths` in the Issue body and answer `resume` |
| `requires evaluation failed after N repair(s) in step verify` | The repair limit on `verify` was reached (`steps.verify.repair.max`, `2` in the extracted config) | Fix by hand, then `python3 -m issuesmith andon answer <id> resume_from_verify` |
| Rule `prepare.stale_base_conflict`, `p0.base_rebase_conflict` or `base_freshness.rebase_conflict` | Rebasing the branch onto `origin/<base>` conflicted on `prepare`, on repair or on `verify` | Rebase by hand in the worktree, then answer the offered `resume_from_<step>` |
| Resume stops and names `resume <issue> --rebuild`; the only andon answer offered is `design_changed` | Design or Acceptance Criteria edited after `prepare` recorded them in `issuesmith-design.json` | `python3 -m issuesmith andon answer <id> design_changed` or `python3 -m issuesmith resume <issue> --rebuild`; deletes the worktree and the branch, local and remote |
| The design itself is wrong | The design phase produced the wrong plan | `python3 -m issuesmith andon answer <id> redesign` (offered on steps after the design phase) |

## Versioning and compatibility

### Public API Stability

issuesmith is pre-1.0 and follows `0.Y.Z`: a `Y` bump may change or remove public API, a `Z` bump does not. The seven modules in the [Public API](#public-api) table are the supported surface; anything else may change in any release. Bundled reference-line step modules and the files under `issuesmith.lines.*/files/` may change in `0.Y.0` releases; module path changes are listed under Breaking in [CHANGELOG.md](./CHANGELOG.md).

### Deprecated API

No symbols are currently deprecated. Retired interfaces are listed under Deprecated and Removed in [CHANGELOG.md](./CHANGELOG.md); they must not reappear in the CLI or Public API tables above.

## License

MIT (SPDX `MIT`). See [LICENSE](./LICENSE).
