# issuesmith

issuesmith implements an **agent-first software factory**: a production line that moves a GitHub Issue from design through implementation, inspection, and merge. Deterministic Python gates judge what an LLM changed; **andons** pause the line with typed questions when progress cannot continue; after an answer, runs resume toward merge.

The package bundles gates, a request queue with triage, LLM role switching, label projection, andons, and the single CLI workflow templates call. [ghdag](https://github.com/sumipan/ghdag) runs DAGs, polls labels, and advances phases. issuesmith is not a scheduler and does not call an LLM API: LLM steps run through engine CLIs (`claude`, `codex`, `cursor`) that ghdag dispatches. The wheel ships a reference develop line (`issuesmith.lines.develop`) that `config extract-line` writes to disk.

## Status

![stability](https://img.shields.io/badge/stability-pre--1.0-orange) [![version](https://img.shields.io/github/v/tag/sumipan/issuesmith?sort=semver&label=version)](https://github.com/sumipan/issuesmith/releases) ![ci](https://github.com/sumipan/issuesmith/actions/workflows/ci.yml/badge.svg?branch=main) ![python](https://img.shields.io/badge/python-%3E%3D3.14-blue) ![license](https://img.shields.io/badge/license-MIT-green)

issuesmith is pre-1.0. Public interfaces can change in any `0.Y.0` release. Breaking changes are listed in [CHANGELOG.md](./CHANGELOG.md).

To report a security vulnerability, see [SECURITY.md](./SECURITY.md).

## Installation

Replace `<tag>` with a tag from [GitHub releases](https://github.com/sumipan/issuesmith/releases). Install ghdag first (it is not on PyPI), then issuesmith:

```bash
pip install "ghdag @ git+https://github.com/sumipan/ghdag.git@v0.169.0"
pip install "issuesmith[ghdag] @ git+https://github.com/sumipan/issuesmith.git@<tag>"
```

| Item | Value |
|---|---|
| Python | `>=3.14` (tested on 3.14, 3.15) |
| Dependencies | `pyyaml>=6.0.3`, `ruamel.yaml>=0.17.22`, `packaging>=20.0` |
| `[ghdag]` extra | `ghdag>=0.169.0` |
| `[dev]` extra | `pytest>=7.0.0`, `pytest-timeout>=2.3.1`, `pytest-cov>=4.0.0`, `mypy>=1.10.0`, `ruff>=0.4.0`, `setuptools>=64`, `wheel`, `ghdag>=0.169.0`, `import-linter>=2.17` |
| Console script | `issuesmith` (`issuesmith.cli:main`) |

See [TESTING.md](./TESTING.md) for what tests should and should not pin.

## Quick Start

Work in an empty directory. This walkthrough uses the local forge, so it needs no GitHub token and no engine CLI:

```bash
mkdir -p .ghdag
printf 'forge: local\nforge_root: forge\n' > .ghdag/config.yml
python3 -m issuesmith config extract-line develop .
python3 -m issuesmith doctor
python3 -m issuesmith config show
python3 -m issuesmith queue status
python3 -m issuesmith andon list
python3 -m issuesmith observe --json
python3 -m issuesmith queue tick
```

The local forge is selected by `forge` / `forge_root` in `.ghdag/config.yml` in the working directory.

`config extract-line` fails if its target files exist. It writes:

- `issuesmith.yaml`: eight steps (design, split, prepare, implement, verify, review, merge, repair) and three engine roles (design, implementation, review)
- `workflows/develop/workflow.yml`: the ghdag workflow with entry labels `issuesmith:design-ready`, `issuesmith:split-ready` and `issuesmith:develop-ready`
- `workflows/develop/templates/*.md` and `workflows/develop/prompts/*.md`: step shell templates and LLM orders

A real run needs:

- a GitHub token (`GITHUB_TOKEN` or `GH_TOKEN`) instead of the local forge, and the engine CLIs named in `engines`;
- the watcher and the runner, each in its own terminal (`mkdir -p jobs` first):

```bash
python3 -m ghdag watch workflows --exec-jsonl jobs/exec.jsonl
```

```bash
python3 -m ghdag run jobs/exec.jsonl --hooks issuesmith.lines.develop.hooks
```

Custom steps are described in [Protocols and extension points](#protocols-and-extension-points). Agent entry points: [llms.txt](./llms.txt), `issuesmith mcp` ([MCP tools](#mcp-tools)), and the skills [file-issue](src/issuesmith/skills/file-issue/SKILL.md), [operate-line](src/issuesmith/skills/operate-line/SKILL.md) and [report-line](src/issuesmith/skills/report-line/SKILL.md). Installed users find the skills at `issuesmith/skills/<name>/SKILL.md` inside the package.

## Concepts

| Term | Meaning |
|---|---|
| phase | A group of steps in the line config (`phases`); the design phase comes first. |
| step | One unit of work in a phase, such as `prepare`, `verify` or `review`; its gates are listed in `steps.<id>.requires`. |
| gate | A check registered in `GATE_REGISTRY` that a step must pass before the Issue moves on. |
| andon | A stop raised when the line cannot continue; answer it with `python3 -m issuesmith andon answer <id> <action>`. |
| queue | The list of Issues waiting to be dispatched, managed with `queue` subcommands. |

- design: the Issue body holds the design and Acceptance Criteria; `scope:milestone` Issues stop at `prepare`.
- `prepare`: creates the worktree and branch, then runs the `prepare` gates; a stop raises an andon (see [Troubleshooting](#troubleshooting)).
- `implement`: the agent edits files inside `allow_paths`, which is re-read from the Issue body on every dispatch; `target_repo` and `base_branch` keep their first-dispatch values. Before the LLM runs, wip commits that an interrupted run left at the branch tip (trailer `Issuesmith-Wip: true`) are moved back into the working tree as uncommitted changes, and the order says so. An issue can list tests it repairs with `repairs_tests` in the leading yaml block (a non-empty list of `id` (JUnit `classname::name`) and `file` pairs; a malformed value is refused by the context hook). If the engine exits 0 and makes no commit, the step runs those tests itself with the command from `.issuesmith/checks.yaml` (`test.report: junit`). When the worktree is clean, HEAD equals `origin/<base>` and every listed test passes, it posts a comment with the base commit and the test ids and finishes with `IMPL_DONE` without a change; `review dispatch` then passes an empty diff for that commit (`REVIEW_PASS`, no review engine call) and `merge` closes the issue with result `pr: -`.
- `verify`: runs lint, tests and scope checks on the branch; a violation rejects the step and ghdag redoes from `implement` (the redone `implement` task runs the `repair` step with the violations), up to `redo.max` in the workflow. The andon limit comes from `steps.verify.repair.max`.
- `review`: the `review` gate checks the pull request; a rejection makes ghdag redo `implement`, `verify` and `review` with the findings, up to `redo.max` in the workflow. The andon limit comes from `steps.review.repair.max`.
- `merge`: the pull request is merged and the worktree and branch are cleaned up.

### Who may drive the line by comment

The line acts on comments that carry its markers: andon records, answers and notes, result comments, pipeline branch comments and consolidation comments. `issuesmith.comment_trust` decides which of them are believed. Comments without a marker are never filtered.

- Rule 1: a marked comment is believed when its author is the login of the line's own token.
- Rule 2: a marked comment is also believed when its author has `admin` or `write` permission on the Issue repository (GitHub reports `maintain` as `write`).
- Local forge: the line's login is `local`; only comments by `local` are believed, because the local forge has no collaborator list. No API call is made.

A marked comment from any other author, or without an author, is skipped and logged as a warning that names the Issue, the comment id, the author, the kind and the reason (`no_author`, `no_write_permission`, `permission_unreadable`, `token_login_unreadable`); the body is never logged. A skipped andon answer leaves the andon open; a skipped record or note does not exist for the line. The `andon-answered-by` tag is plain text and never decides trust.

When the token login or a permission cannot be read, the line does not guess: the comment is skipped, and a caller that would post a comment because it found no matching one posts nothing in that pass (`andon answer` raises `CommentTrustUnavailableError`; `answer_if_open`, auto answers, `andon note` and the closed-andon rows are skipped; `labels reconcile` leaves the labels unchanged). A definite permission is cached for the process; an unreadable one is retried after 300 seconds. To answer by comment, give the account write permission; otherwise answer with `python3 -m issuesmith andon answer` using the line's token.

### Reference line gates by step

Gate ids for each step's `requires` list appear in the extracted `issuesmith.yaml`. Definitions are in [Gates](#gates).

| Step | `requires` gates |
|---|---|
| `prepare` | `deps`, `design_lint`, `ac_format`, `scope_coupling`, `allow_paths_forbidden`, `scope_breadth` |
| `verify` | `base_freshness`, `lint`, `tests`, `pr_scope`, `ac_contract` |
| `review` | `review` (bound gate; see [Gates](#gates)) |

### Labels and phases

Labels show the state of an Issue. They are computed from the recorded state each time it changes.

- **One phase label.** `<namespace>:<phase>-ready`, `-running` or `-done`. When several phases have a state, the phase declared later in `phases` is shown. The `preconditions` labels of running and done phases stay on the Issue.
- **One andon label.** When several kinds are open, the order is `broken`, `decision`, `blocked`. A step start keeps the label of an andon that has no answer yet and clears the others; only `andon answer` (or an observe or closing record) closes an andon. Answering one andon keeps the label of the andons still open on the Issue: the label follows the most urgent kind left. A manual `issuesmith resume` leaves an open andon open: answer it with `andon answer <id> resume` instead.
- **Markers.** `queued` and `waiting` are added next to the phase label.
- `waiting-deps` and `rejected` are set by the queue, not by this projection.
- An Issue closed as `not_planned` or `duplicate` counts as not planned. Any other closed Issue counts as completed.

### Andon causes and answers

Each andon gets a cause from its recorded facts and rule ids. When several rule ids point to different causes, the strongest one is used.

| Cause | Typical source | Suggested fix (`fix_kinds`) |
|---|---|---|
| `issue_design` | design, scope or Acceptance Criteria gates; repair gave up | `edit_issue` |
| `base_failure` | repair gave up on tests that already fail on the base branch | `fix_line` |
| `line_defect` | a gate error, a mistake in the line config, or a review engine that refused an unavailable model (`review.<step>.model_unavailable`) | `fix_line` |
| `environment` | engine authentication, worktree, test timeouts or local file problems | `clean_env` |
| `review_failed` | review findings that were not resolved | `edit_issue`, `review_override` |
| `contention` | a conflict with other changes | `diagnose` |
| `transient` | engine timeouts, engine errors, quota, failed API calls | `diagnose` |
| `unknown` | no rule matched | `diagnose` |

`fix_kinds` is empty when an agent is allowed to answer one of the actions.

| Answer | Effect |
|---|---|
| `resume` | Continue from the stopped step |
| `resume_from_<step>` | Run that step and the steps after it again |
| `widen:<files>` | Add the files to `allow_paths`, then resume from the step the andon names (the failed step for a repair andon). When an upstream step has not succeeded, resume from the first failed upstream step instead, as `resume_from_<step>` does. It is not offered when no such step can be resumed. |
| `redesign` | Start a new design; offered only for steps after the design phase |
| `reject` | Close the pull request, remove the Issue from the queue and close the Issue as not planned |

Only answers posted with the line's token or by an account with write permission count; see [Who may drive the line by comment](#who-may-drive-the-line-by-comment).

### Milestone parents and children

With `milestone_chain.enabled: true`, each queue tick moves a milestone Issue forward:

1. When the design phase is done, the split phase is queued.
2. When the split phase is done, the children are validated. If there are no children, or one of them fails validation, the chain halts and a comment on the parent says why.
3. Children are queued for the implementation phase when their dependencies are done. With `auto_develop: false`, this step is left to you.
4. When every child is closed, the parent is closed.

A read failure does not halt the chain: when the child list or a dependency cannot be read, the tick is skipped with a warning and the chain retries on the next tick. Only a dependency that answers "not found" halts it. A child that a person removed with `queue dequeue` stays out of the chain until it is queued again with `queue enqueue`; a child dropped by the tool, rejected or skipped is queued again.

A milestone parent itself is never implemented: `prepare` stops with the rule id `prepare.milestone_parent`.

### Periodic pass

Run `python3 -m issuesmith tick --all` at a regular interval. For the current line, and then for each line in `line_configs`, it runs `queue tick`, `observe --apply`, `andon auto-answer --apply` and `main-health`. A failed command does not stop the next ones; the exit code is 1 when any of them failed.

`observe` raises an andon when a workflow run has stopped, a dispatched task never started, a task runs longer than `observe.task_timeout_minutes`, a milestone chain has halted, the same step keeps failing across Issues, the base branch is red, or the GitHub API budget is low. Stalled Issues, orphaned processes, label drift and "all engines paused" are only reported.

## Configuration
### Config file resolution
`get_config()` loads the configuration once per process (to read the file again, call `load_config(path)`, which reads it on every call). `load_config(path)` looks for the file in this order: the `path` argument, `ISSUESMITH_CONFIG`, `issuesmith.yaml` in the current directory or a parent, then `issuesmith.yaml` at the root of the issuesmith source checkout. A named file that does not exist, or no file found at all, raises `ConfigError` with code `NOT_FOUND`. Relative paths in the file resolve against the directory that holds it. `python3 -m issuesmith config schema` prints the JSON Schema for the resolved shape (`issuesmith-config`); `config schema <name>` prints another bundled schema (`issuesmith-config`, `target-checks`, `language-pack`, `issue-metadata`); the bundled file is `src/issuesmith/schemas/issuesmith-config.schema.json`. Target repositories may supply `.issuesmith/checks.yaml` (keys `setup`, `lint`, `test`, `version`; schema: `config schema target-checks`); the `lint` and `tests` worktree gates run them when it exists and are skipped otherwise.
### Environment variables
| Name | Default | Description |
|---|---|---|
| `ISSUESMITH_CONFIG` | (unset) | Path to `issuesmith.yaml` |
| `ISSUESMITH_CALLER_STEP` | (unset) | Set for the duration of `dispatch` to the dispatched step id; `ensure_base_included` reads it when reconciling the base branch |
| `ISSUESMITH_READ_ONLY` | (unset) | When set, only read-only CLI fragments are allowed (`andon list`, `queue status`, …); other commands exit with `READ_ONLY` |
| `ISSUESMITH_REPAIR_ACTIVE` | (unset) | Set internally during a repair run to stop nested repairs |
| `ISSUESMITH_ANDON_ID` | (set for `andon.on_raise`) | Andon id; set by issuesmith for the `andon.on_raise` command |
| `ISSUESMITH_ANDON_ISSUE` | (set for `andon.on_raise`) | Issue number of the andon; set by issuesmith for the `andon.on_raise` command |
| `GHDAG_TASK_UUID` | (set by ghdag) | Current DAG task UUID, recorded as `parent_uuid` in metrics and dispatch |
| `GHDAG_REDO_ATTEMPT` | (set by ghdag) | Redo attempt number; internal |
| `GHDAG_REDO_REASON_PATH` | (set by ghdag) | Path to the redo reason file; internal |
| `GHDAG_REDO_PREVIOUS_RESULT` | (set by ghdag) | Path to the previous attempt's result; internal |

The token (`GITHUB_TOKEN` or `GH_TOKEN`) must be able to read GraphQL `viewer.login` and `repos/{owner}/{repo}/collaborators/{login}/permission` on the Issue repository, so the line can tell who wrote a comment (see [Who may drive the line by comment](#who-may-drive-the-line-by-comment)). A GitHub App installation token cannot read `viewer`; marked comments by other accounts are then skipped unless the permission check alone confirms them.

The names are listed in `issuesmith.env.ENV_VARS`; a test keeps this table in sync. The variables in `_REMOVED_ENV_VARS` (`config.py`) raise `ConfigError` when set.
### `issuesmith.yaml` keys
| Key | Default | Description |
|---|---|---|
| `repo` | (required) | Host repository `owner/name` |
| `phases` | (required) | Phase list (see `phases[]` fields); there are no built-in phases |
| `label_namespace`, `timezone` | `issuesmith`, `UTC` | Managed label prefix; IANA timezone for reports and `--since` |
| `supported_repos`, `host_is_repo_checkout` | `[]`, `true` | Repositories allowed as cross-repo targets; whether the config directory is a checkout of the issue repository. When false, issues targeting that repository (or with no target_repo) use the clone under `paths.external_dir`, and the repository must be listed in `supported_repos` |
| `paths` | see `paths` keys | Queue, state, metrics, worktree, template paths |
| `engines.<role>` | see `engines.<role>` fields | Per role: `heavy`, optional `light`, `timeout_sec` (finite number >= 0; `0` means no timeout from config) |
| `concurrency`, `line_configs` | `default: 1`; `{}` | `concurrency` keys: `default`, `per_engine` (`{}`), `max_dispatch_per_tick` (`1`: requests started per queue tick; each engine still stops at its `per_engine` limit). `line_configs` maps a workflow name to the path of that line's config file; each file must exist |
| `milestone_label`, `milestone_chain` | (unset); `enabled: false` | `milestone_label` marks split-parent Issues; set it together with a split phase and `milestone_chain.enabled: true`. `milestone_chain` keys: `enabled`, `child_priority` (`normal`; `high`, `low`), `auto_develop` (`true`) |
| `steps.<id>` | none (no built-in steps) | Per-step settings (see `steps.<id>` fields); `steps.*.repair` and `steps.*.review` reject unknown keys |
| `label_write_guard`, `merge_method` | `warn`, `merge` | `warn` or `enforce` for label writes from steps; `merge`, `squash` or `rebase` for how the merge step merges pull requests |
| `forbidden_pr_paths`, `forbidden_pr_paths_except` | `jobs/**`, `logs/**`, `.sessions/**`, `*.jsonl`, `*.pid`, `*.lock`; `[]` | Paths a PR may not touch; glob patterns exempt from that (they must still match allow_paths; `tests/**/fixtures/**` is always exempt) |
| `terminal_labels`, `terminal_without_merge` | `[]`, `[]` | Labels that mark a finished Issue; labels that mark one finished without a merge (names without `:` get the `label_namespace` prefix) |
| `scope_gate`, `scope_size` | `enabled: true`; `max_files: 8`, `max_concerns: 4` | `scope_gate` is the allow_paths size gate: `max_files` (`80`), `max_lines` (`20000`), `hard_max_files` (`200`). `scope_size` is the design-doc size check: `max_files`, `max_concerns` |
| `api_brake` | `enabled: false`, `min_remaining: 800` | GitHub API brake |
| `path_env_prefixes`, `target_remotes` | `[]`, `{}` | Extra directory prefixes prepended to `PATH` when resolving launcher commands relative to the config file; map of `supported_repos` entries to non-GitHub clone URLs (also used for merge-without-pr targets) |
| `metrics` | `done_step` unset, `repair_templates: []`, `cause_targets: {}` | Rework metrics (rejects unknown keys); the bundled develop line sets `done_step` to its last step (`merge`); `done_step` is a step id or a non-empty list of step ids; a string must name a step declared under `steps` or the `entry_step` of a phase without `steps`; in a list at least one entry must be such a step and the others may be former step names, so completions recorded before a rename keep counting |
| `derived_allow` | `ledger_globs: [tests/conventions/known_*.txt]` | Rejects unknown keys. Let repair (and impl ahead of repair) edit tests outside allow_paths when they reference in-scope changes, or shrink matching ledgers; newly failing tests still extend the set via TestsGate, including repository `.md` files those tests name in source (`[]` turns ledger derivation off) |
| `observe` | see `observe` keys | Observe thresholds and `main_health`; unknown keys are rejected |
| `andon.auto_answer` | `[]` | Auto-answer rules: `name` (unique), `match` (non-empty; key `rule_id`; both repair oscillation andons, from the requires loop and the redo check, have `rule_id` `repair.oscillation`), `action`, `max_per_issue` (`1`), `max_files` (`5`, used only by `widen_repair_candidates`). Action `widen_repair_candidates` answers `widen:<files>` from `facts.repair_widen_candidates` (set on every `repair.gave_up` andon, where the repair step leaves untracked and git-ignored files out of the list, and on an `implement.no_commit` andon whose reply named `widen:` files); for an `implement.no_commit` andon (whatever its step is called) it also refuses unless every entry is a test file (a `tests`/`test` directory part, or `test_*.py`, `*_test.py`, `conftest.py`) or in the same package (parent directory) as an allowed path from `facts.widen_allowed_paths`, with reasons `outside_package: <entry>` or `missing: widen_allowed_paths` (see the commented example in the bundled `issuesmith.yaml`); it refuses the whole list (no answer, `auto_answer_refused` escalation with a `reason`) when the list is missing, empty, longer than `max_files`, or has an absolute, `..`, comma, directory, wildcard or `.md` entry; a resume (`resume` or `resume_from_<step>`) is refused with reason `model_unavailable` for a `review.<step>.model_unavailable` andon; unknown rule keys are rejected |
| `andon.diagnose` | `enabled: false`, `step: diagnose`, `handler: diagnose`, `reuse_days: 7`, `role: design` | Diagnosis run for andons; unknown keys are rejected |
| `andon.agent_answer.after_issue_edit` | `false` | For `issue_design` andons, allow one agent `resume_from_<step>` answer when the Issue body is edited after the andon is raised (requires a forge with GraphQL) |
| `andon.on_raise` | `[]` | Command (argument vector, no shell) started once, detached, after an andon is posted, labeled and recorded; gets `ISSUESMITH_ANDON_ID` and `ISSUESMITH_ANDON_ISSUE`; exit status is not observed |
| `language_pack`, `pin_packages` | (unset: `EN`), `[]` | Path to a language pack YAML (see [Language packs](#language-packs)); package names the `pin_bump` gate watches for pin changes in feature Issues (empty watches none) |
#### `engines.<role>` fields
`design` and `implementation` have built-in defaults: `design` has `heavy` `[[claude, claude-opus-4-6], [codex, gpt-5.6-sol]]`, `light` `[[claude, claude-sonnet-4-6], [codex, gpt-5.5]]`, `timeout_sec` `1800`; `implementation` has `heavy` `[[claude, claude-sonnet-4-6], [cursor, auto]]`, no `light`, `timeout_sec` `3600`. Any other role name may be declared; the starter config adds `review`. `heavy` and `light` are ordered `[engine, model]` pairs (state selection is tried first, then the rest in list order); without `light` the heavy route serves the light tier.
#### `phases[]` fields
| Field | Default | Description |
|---|---|---|
| `name` | (required) | Phase name, unique (a duplicate raises `ConfigError`); labels are `<namespace>:<name>-ready` / `-running` / `-done` |
| `role` | (required) | `design` or `implementation` (at most one design phase) |
| `entry_step` | (required) | Step id that starts the phase |
| `handler` | (required) | Workflow handler name |
| `preconditions`, `excludes` | `[]`, `[]` | Labels required before the phase can start; labels that block it (names without `:` get the namespace prefix) |
| `repos` | `[]` | Target repositories the phase runs for; empty means every target, others pass through to the next phase |
| `writes_files` | `true` | Whether the phase writes files |
| `advance_when` | `[]` | Predicates from `PRECONDITION_REGISTRY` or `module.path:attr` references |
| `steps` | `[]` | Step ids in run order; empty means `[entry_step]`. A step may belong to one phase only. Each name must be declared under `steps`; an unknown name raises `ConfigError` naming `phases[i].steps[j]` |
| `then` | (unset) | Phase requested from the queue for the Issue when this phase finishes successfully, if the Issue passes that phase's `preconditions`, `excludes` and `advance_when`; the queue starts it on a later queue tick with the usual checks (capacity, blocks, `allow_paths` conflicts), and only while the queue runs. Otherwise the phase ends with `-done`. Must name another declared phase |

#### `steps.<id>` fields
| Field | Default | Description |
|---|---|---|
| `module` | `""` | Python module implementing the step; required unless `check_of` is set |
| `template` | (unset) | Template path for LLM steps |
| `requires` | `[]` | Gate ids (or `module.path:attr`) evaluated after the step |
| `recheck` | `[]` | Gate ids to re-run when HEAD moved during the evaluation of a step without `check_of`; a `check_of` step does not read it |
| `input_kind`, `accepts` | `issue`, `[]` | `issue`, `worktree` or `artifact`; `accepts` lists gate ids evaluated after the gates in `requires` (validated like `requires`; skipped on the repair step) |
| `check_of` | (unset) | Id of the step this step checks; the step is evaluated once and either rejects for a ghdag redo (a `redo:` entry in the workflow) or raises an andon. It is the only step kind that starts an LLM repair. The bundled `verify` and `review` use it with `check_of: implement` |
| `conflict` | (unset) | `conflict: reject` makes the merge step reject the result on a redoable conflict so ghdag redoes it |
| `repair.max` | `3` | Only on a step with `check_of`; loading `repair` on another step fails with `ConfigError`. Repair attempts for blocking violations (`0` disables repair). On a `check_of` step it is the no-progress limit and the base of the safety limit `repair.max` + initial blocking violations; the number of redos is also capped by `redo.max` in the workflow |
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
| `concurrency` | (unset) | File whose `default` / `per_engine` / `max_dispatch_per_tick` override the `concurrency` section, per engine for `per_engine`; a missing file is ignored |

The environment variables `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH` and `AGENT_SKILLS_DIR` are rejected; set the matching `paths` keys instead. A `.issuesmith-engine` file is not read; the engine choice lives in `paths.engine_state`.
#### `observe` keys
| Key | Default | Description |
|---|---|---|
| `stall_minutes`, `task_timeout_minutes` | `120`, `90` | Minutes without progress before an Issue counts as stalled; minutes before a task counts as timed out |
| `systemic_min_issues`, `systemic_window_minutes` | `2`, `60` | Issues that must fail the same way within the window (minutes) to count as a systemic failure |
| `forge_max_consecutive_errors`, `max_api_calls` | `3`, `8` | Consecutive forge errors before the forge counts as unavailable; API calls per observe run |
| `main_health` | (unset: off) | Required `worktree` and `command`; `base_branch` (`main`), `timeout_seconds` (`1800`, must be `>= 0`), `halt_on_red` (`true`). Unknown keys are rejected. A missing worktree is created detached from `repo_root`. A red main halts each phase that holds the `metrics.done_step` steps (`phase:<name>`); when no such phase is found nothing is halted and a `main_red_halt_phase` andon names the setting. Full output goes to `issuesmith-main-health.log`; a red status keeps `output_tail` in state. With `halt_on_red: false`, a red main still raises the `main_red` andon (shown in `andon list` and `queue status` until main is green) but does not halt a phase, and clears a halt raised by `main_red` |
| `workflows` | `[]` | Non-issuesmith ghdag workflows watched for `dag_terminated`: `name` (workflow id) and optional `label_namespace` (defaults to `name`). Entries named like the host `label_namespace` are ignored; duplicate names raise `ConfigError` |

## CLI Reference

Run a command as `python3 -m issuesmith <command>` or through the `issuesmith` console script. The table lists every top-level command; `issuesmith` with no arguments prints the same names as a hint and exits 2. Every command and nested subcommand accepts `--help` / `-h`, prints usage and exits 0.

| Command | Description |
|---|---|
| `context <issue_number>` | ghdag context hook: Issue YAML metadata and step context (metadata schema: `config schema issue-metadata`) |
| `gate-preflight (--gate G \| --step S) --body-file F [--labels-file F] [--json]` | Run a declared rule-class gate (`--gate`) or the Issue gates of `steps.<id>.requires` (`--step`) against an Issue body |
| `verify <step_id> [<issue>] [--body-file F] [--labels-file F] [--prev-report F] [--json]` | Deterministic verify for a step with `steps.<id>.verify: design_doc` (`VERIFY_RECOVERY:` markers; `--prev-report` adds oscillation detection) |
| `queue <subcommand>` | Request queue (see [queue](#queue-subcommands)) |
| `deps check <issue> [--json]` | Extract and check Issue dependencies |
| `tier <step_id> [--json]` | Pick light or heavy model tier when `steps.<id>.tier` is set (`design_doc` or `pr_diff`); `--json` prints `{"step_id", "tier"}` |
| `comments` | Pipeline comment filter (reads a JSON object from stdin) |
| `gh <gh-args...>` | Issue / PR helpers on the ghdag forge client, with label and target guards (does not shell out to the `gh` CLI) |
| `engine <subcommand>` | LLM role switcher and runner (see [engine](#engine-subcommands)) |
| `dispatch <step_id> [key=value ...]` | Live re-render runner for shell step bodies |
| `publish --issue N --branch B --base B --worktree W --repo R --issue-repo R [--allow-paths A] [--target-count N]` | Push the branch and open or reuse the PR; a branch that changes the version line in `pyproject.toml` stops with `DIFF_GATE_FAILED` |
| `labels reconcile [--fix] [--json]` | Report (or fix) managed-label divergences on all open Issues; an Issue whose comments cannot be read, or whose andon label listing failed, is left unchanged and a warning is logged |
| `labels reset <issue>` | Reset the managed labels of one Issue |
| `doctor [--json]` | Runtime environment health check |
| `version-bump --worktree W --base B` | Deterministic `pyproject.toml` bump and CHANGELOG fold (see below) |
| `resume <issue> (--from STEP \| --phase PHASE \| --rebuild) [--workflow W] [--handler H] [--mark-done STEP] [--force]` | Resume a workflow; `--workflow`, `--handler`, `--mark-done` (repeatable) and `--force` apply to `--from` |
| `andon list [--all] [--json]` | List open (unanswered) andons; `--json` adds `raised_at` and `notes`. An open andon that belongs to no Issue (`main_red`, `github_api_low`) is listed as well, with `issue: 0`, `step: observe` and empty `actions`; it closes by itself when its condition clears. A step start keeps the label of an unanswered andon, so a restarted step does not hide it from this list |
| `andon answer <andon-id> <action> [--by human\|agent] [--via V] [--via-job J]` | Post the answer, remove the label and call the resume hook. A `widen:<files>` answer adds the files to `allow_paths`, then resumes from the step the andon names (the failed step for a repair andon). When an upstream step has not succeeded, resume from the first failed upstream step instead, as `resume_from_<step>` does. It is not offered when no such step can be resumed. A `widen:<files>` answer that cannot update the Issue body or resume exits with `error[FAILED]` (`answered <id> but widen failed: <reason>`) and a hint to edit `allow_paths` and run `issuesmith resume`. An action that would resume from a step whose upstream has not succeeded is refused (for `widen:` only when no root step can be resumed) (non-zero exit, alternatives printed) and the andon stays open; `actions[]` of `andon list --json` offers `resume_from_<root failed step>` instead. For a `repair_limit` andon it recommends `resume_from_<nearest upstream step with a template>` (`implement` on the develop line); a `repair_limit` andon with cause `review_failed` has no default resume: the resumes are listed with `source: repeated` and `fix_kinds` recommends `edit_issue`. `--by` is required unless stdin is a terminal and `GHDAG_TASK_UUID` is not set (a person typing outside a DAG job), in which case it records `human`. Without it the command exits with `error[MISSING_ARGUMENT]`, records nothing and leaves the andon open; scripts and jobs pass `--by agent`, or `--by human` when answering on behalf of a person. An andon without an Issue (`issue: 0`) is refused with `error[INVALID_VALUE]` and nothing is posted. A resume action (`resume`, `resume_from_<step>`, `premise_confirmed`, `widen:<files>`) on an Issue whose design changed after `prepare` is refused with `error[FAILED]` and a hint to answer `design_changed`; nothing is recorded and the andon stays open. An action that is neither offered, nor a documented form, nor the action of a matching `andon.auto_answer` rule is refused with `error[INVALID_VALUE]`; nothing is posted and the andon stays open. An andon that is already answered is refused with `error[NOT_FOUND]` (`Andon already answered`); answers to one Issue on the same machine are serialized through `andon-answer-<issue>.lock` next to `paths.queue_lock` |
| `andon auto-answer [--apply] [--json]` | Plan (or apply) the `andon.auto_answer` rules; answers that are refused, or whose resume failed, are left out of `answers`; a failed resume is listed in `escalations` as `resume_failed` with the reason in `summary`, and commented on the Issue |
| `andon diagnose [--apply] [--json]` | Plan (or apply) deterministic diagnosis bundling and triggers |
| `milestone status <parent> [--json]` | Show the milestone chain status |
| `milestone resume <parent>` | Resume milestone chain progress |
| `milestone consolidate <child> --into <sibling>` | Mark a child as consolidated into a sibling so the chain treats it as merged when the sibling merges |
| `config show [--json]` / `config schema [<name>]` | Print the resolved configuration / a bundled schema (default `issuesmith-config`) (see [Configuration](#configuration)) |
| `config extract-line <line_name> <dest_dir>` | Extract a bundled line configuration into a directory |
| `observe [--apply] [--json]` | Collect observe events; `--apply` also runs the policy actions |
| `metrics rework [--since YYYY-MM-DD] [--issue N] [--audit PATH] [--json]` | Rework report from `paths.metrics` and an optional ghdag audit JSONL; `--since` uses `timezone` |
| `metrics leadtime [--since YYYY-MM-DD] [--issue N] [--json]` | Lead-time and wait metrics from queue and execution logs for a period |
| `preexisting-failures list [--json]` | Tests recorded as failing on the base branch (`issuesmith-preexisting-failures.jsonl` next to `paths.exec_jsonl`), newest first |
| `main-health [--rerun] [--json]` | Run `observe.main_health.command` on the base branch; writes `issuesmith-main-health.json` and `issuesmith-main-health.log` next to queue state. `--rerun` runs the command even when the base commit equals the saved one |
| `tick --all` | One pass over the current line and every `line_configs` line: queue tick, observe --apply, andon auto-answer --apply and main-health, each in a child process |
| `rehearse check-steps [--config PATH] [--json]` | Rehearse the `check_of` step flows against a temporary forge and worktree with pass and fail scenarios; exits 1 when a scenario does not match |
| `mcp` | Stdio MCP server with read-only and state-changing tools (see [MCP tools](#mcp-tools)) |

`version-bump` prints `VERSION_BUMP_TYPE` and `VERSION_BUMP_REASON`, then commits `chore: bump version to <new>`. It bumps Y (minor) only for a breaking commit marker (`type!:`, `BREAKING CHANGE:`), a name removed from a literal `__all__`, an incompatible parameter change of a public name, or an entry-point / `[project.scripts]` key that was removed or whose value changed; adding names or keys, and every other change, bumps Z (patch); never X. A `--worktree` that does not exist or has no `pyproject.toml` fails with `error[NOT_FOUND]` (exit 1) and prints nothing on stdout.
A non-empty `## Unreleased` section in `CHANGELOG.md` becomes the release notes of the bumped version.


### MCP tools

`issuesmith mcp` speaks newline-delimited JSON-RPC on stdio. The tools are the entries of `issuesmith.operations.OPERATIONS` that declare an MCP tool; each returns the same data as its CLI command. A tool that changes state acts on the real queue and forge, and its description starts with `Changes state: ` (the others start with `Read-only: `). Commands without a tool carry the reason in `OPERATIONS`. Anything a tool prints, or a child process it starts prints, goes to stderr, never into the JSON-RPC stream.

| Tool | Changes state | CLI equivalent |
|---|---|---|
| `issuesmith_andon_answer` | yes | `andon answer ID ACTION` (as agent, only actions with `agent_may_answer`) |
| `issuesmith_andon_diagnose` | yes | `andon diagnose [--apply] --json` |
| `issuesmith_andon_list` | no | `andon list --json` |
| `issuesmith_comments` | no | `comments` (body and comments as arguments instead of stdin) |
| `issuesmith_config_schema` | no | `config schema [name]` |
| `issuesmith_config_show` | no | `config show` |
| `issuesmith_deps_check` | no | `deps check N` |
| `issuesmith_doctor` | no | `doctor --json` |
| `issuesmith_engine_check` | no | `engine check --json` |
| `issuesmith_engine_show` | no | `engine show --json` |
| `issuesmith_labels_reconcile` | yes | `labels reconcile [--fix] --json` |
| `issuesmith_metrics_leadtime` | no | `metrics leadtime --since … --json` |
| `issuesmith_metrics_rework` | no | `metrics rework --since … --json` |
| `issuesmith_milestone_resume` | yes | `milestone resume N` |
| `issuesmith_milestone_status` | no | `milestone status N --json` |
| `issuesmith_preexisting_failures` | no | `preexisting-failures list --json` |
| `issuesmith_queue_audit` | yes | `queue audit --json` (purges orphan `active_order` ids) |
| `issuesmith_queue_dequeue` | yes | `queue dequeue --request-id ID --reason R` (reason required) |
| `issuesmith_queue_doctor` | no | `queue doctor --json` |
| `issuesmith_queue_enqueue` | yes | `queue enqueue` (always `--actor-kind automation`, no `--force`) |
| `issuesmith_queue_release` | yes | `queue release --issue N --json` |
| `issuesmith_queue_status` | no | `queue status --json` |
| `issuesmith_queue_unblock` | yes | `queue unblock` (needs `kind` or `scope`) |
| `issuesmith_rehearse_check_steps` | no | `rehearse check-steps [--config PATH] --json` |
| `issuesmith_resume` | yes | `resume N` with exactly one of `--from` / `--phase` (no `--force`, no `--rebuild`) |
| `issuesmith_tier` | no | `tier <step> ... --json` |

### `engine` subcommands

| Subcommand | Description |
|---|---|
| `engine show [--json]` | Print the effective engine and model per role |
| `engine check [--json]` | Validate the command of every engine in each role's routes (from the ghdag engine registry), heavy and light models against the allowlist, and workflow drift |
| `engine clear <engine> [--kind {budget,failure,manual,drain}]` | Clear quota pause sources for an engine (all kinds when `--kind` is omitted) |
| `engine switch <role> <engine> [--model M] [--light-model M]` | Switch one role (`design`, `implementation` or `review`) |
| `engine run-verified <role> <template> --failure-status S --verify V --recover R [--max-loops N] [--recover-tier T] [--skip-verify-on S] [--cwd D] [--tier T] [--success S] [--emit-status S] [vars...]` | Run with a verify / recover loop (`--max-loops` default 2, `--recover-tier` default `light`) |

`engine run`, `engine exec` and `engine resolve` are internal dispatch helpers. `--tier` takes `light` or `heavy`. `engine run-verified` and LLM steps finish stdout with ghdag reply blocks (see [Pipeline status](#pipeline-status-ghdag-reply-blocks)). The `implementation` and `review` roles do not pass `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_REPOSITORIES` or `GITHUB_REPOSITORY` into the LLM child process; `design` does. Order templates may read the issue design from `${issue_body_file}` when the engine supplies it.

### `queue` subcommands

The queue files are located by `paths.queue`, `paths.queue_state` and `paths.queue_lock`; `ISSUESMITH_CONFIG` selects a different config file. Queue paths taken from the config must not resolve inside the installed package; copy the bundled `issuesmith.yaml` into your project first and point `ISSUESMITH_CONFIG` at the copy.

| Subcommand | Description |
|---|---|
| `queue enqueue --issue N --phase {design,split,develop} --source S --actor-kind {human,automation} --priority {high,normal,low} --requested-by X [--force]` | Queue an Issue for a configured phase |
| `queue tick [--seed PATH]` | Triage and dispatch queued requests |
| `queue status [--json]` | Show queue state including `blocks[]` (scope, kind, reason, until, set_by); a malformed `blocks` entry in the state file is shown as `kind=malformed`, scope `all`, and stops all dispatch until it is fixed by hand (a mapping entry can also be removed with `queue unblock`); `--json` also emits a dispatch `plan` snapshot; each active request line shows its recorded wait reason (`wait=<label>`); open andons that belong to no Issue are listed as `observe andon` lines (`observe_andons` in JSON) |
| `queue doctor [--json]` | Report untracked in-flight Issues and stale in_flight entries of finished Issues; if the forge client cannot be built it prints `error[FAILED]` and exits 1 |
| `queue unblock [--kind K] [--scope S]` | Remove matching entries from `blocks[]` |
| `queue dequeue --request-id ID [--reason R]` | Remove a request |
| `queue audit [--json]` | Check queue store integrity |
| `queue release --issue N [--json]` | Remove an in-flight entry of any role when its DAG is not running (recovery only); the next tick will not re-register the issue until its DAG is running again |

`queue tick` respects `concurrency` and `pipeline_not_idle`. Automation requests whose `source` is `night-queue`, `night-queue-seed` or listed in the seed file's `window.extra_sources` (`paths.seed`, default `configs/night-queue.yaml`) dispatch only inside `window.start` / `window.end`; other automation sources are not window-gated.

## Public API

The seven modules below are the supported Python imports, and `issuesmith.__all__` is empty. Any other import path is internal and can change in any release. Hooks in `issuesmith.yaml` are described in [Extending](#extending). Names not listed in this table are internal, even when they are in a module's `__all__`, and may change in any release.

| Module | Symbols |
|---|---|
| `issuesmith.andon` | `AndonRecord`, `AndonSink`, `ResumeBlockedError`, `answer_from_comment`, `from_comment`, `raise_andon` |
| `issuesmith.config` | `ConfigError`, `IssuesmithConfig`, `get_config`, `load_config` |
| `issuesmith.contract` | `Andon`, `LabelWriteForbidden`, `MetadataViolation`, `RetryReason`, `RetrySignal`, `StepConfig`, `StepContext`, `StepResult`, `get_section`, `parse_allow_paths_from_ctx`, `parse_issue_metadata`, `validate_issue_metadata` |
| `issuesmith.forge` | `ForgePort`, `GitHubClient`, `get_forge` |
| `issuesmith.gates` | `GateBuildContext`, `GateBuildError`, `GateEntry`, `PreconditionContext`, `RequiresGate`, `Violation`, `external_target_state`, `normalize_allow_path` |
| `issuesmith.queue` | `QueueBlock`, `QueueStore`, `plan` |
| `issuesmith.verbs` | `close_issue`, `map_step_result`, `resolve`, `run_verified` |

## Gates

Gate ids in `GATE_REGISTRY` are usable in `steps.*.requires`. `input_kind` is the step `input_kind` the gate expects. `pre_llm` gates run before the implementation engine in the implement step. Non-repairable violations raise an andon or block without a repair loop. `review` is the only `STEP_BOUND_GATES` entry; it is set with `steps.<id>.review` and is not a `GATE_REGISTRY` key.

| id | input_kind | pre_llm | repairable | Responsibility |
|---|---|---|---|---|
| `ac_complete` | issue | no | yes | Acceptance criteria are all checked before merge |
| `ac_contract` | worktree | no | yes | Enforce acceptance-contract `paths_must_exist` / `paths_must_not_exist` / `greps_must_be_empty` / `removed_trees` / `references_must_resolve` on the worktree |
| `ac_format` | issue | no | yes | Acceptance-criteria YAML format in the Issue body |
| `allow_paths_forbidden` | issue | yes | no | allow_paths / host_allow_paths overlap with `forbidden_pr_paths` (no repair loop) |
| `base_freshness` | worktree | yes | yes | Worktree includes the configured base branch; auto-fix rebases onto it (merge commits dropped, uncommitted changes kept); conflicts and rebase failures raise an andon; an unreadable `origin/<base>` raises an error instead of passing |
| `change_table_scope` | issue | no | yes | Change-table paths (target / host rows) stay within allow_paths / host_allow_paths |
| `deps` | issue | no | yes | Declared Issue dependencies are satisfied |
| `deps_format` | issue | no | yes | Dependencies section lists `#N` refs in table/list form, not prose-only |
| `design_lint` | issue | no | yes | Design section rules (placeholders, vague acceptance criteria, change table shape) |
| `external_leak` | worktree | no | yes | Secret patterns in changed files: GitHub tokens (`ghp_`, `gho_`, `ghs_`, `github_pat_`), Slack tokens (`xox*-`, `xapp-`), Google API keys (`AIza`), private key blocks, `sk-` / `sk-ant-` / `sk-proj-` API keys, AWS access key id `AKIA`, and `x-access-token:<token>@` URLs. Raises an error when `origin/<base>` cannot be read |
| `lint` | worktree | no | yes | Lint command from the target repo declaration (`.issuesmith/checks.yaml` or skip when absent) |
| `migration_plan` | issue | no | yes | Migration plan sections for `scope:migration` Issues |
| `milestone_consistency` | issue | no | yes | Split plan present without the `scope:milestone` label |
| `milestone_subdesign` | issue | no | yes | Milestone sub-design blocks, dependency inference and fixes |
| `pin_bump` | issue | no | yes | Reject dependency pin changes in feature Issues |
| `pr_scope` | worktree | no | yes | PR diff paths stay within allow_paths (plus derived test paths); deleted paths and the old path of a rename are checked too; raises an error when `origin/<base>` cannot be compared |
| `publish_diff` | worktree | no | yes | `pyproject.toml` version-line changes and exact version asserts under `tests/` in the branch diff (same checks as publish) |
| `scope_breadth` | issue | yes | no | allow_paths file and line counts stay under `scope_gate` limits; oversized scope must be split (no repair loop) |
| `scope_coupling` | issue | no | yes | Caller / test coupling and deletion-reference rules |
| `scope_size` | issue | no | yes | Issue size limits and sub-plan promotion (`split: atomic` skips promotion) |
| `tests` | worktree | no | yes | Test command from the target repo declaration (`.issuesmith/checks.yaml` or skip when absent) |

## Error Reference

### Output contract

Commands routed through `issuesmith.cli` print errors to **stderr** (or as `{"error": {"code", "message", "hint"}}` on stdout with `--json`). Invalid user input never prints a Python traceback.
The first line is `error[<CODE>]: <message>`; when a fix is obvious, `hint: <text>` lines follow (for example the valid commands or options). `issuesmith --help` prints the usage on stdout and exits 0. `gh` forwards everything except its own ready-label and `--repo` checks to `ghdag.github_cli`; it keeps ghdag's stderr and adds one `hint:` line when ghdag reports a not-found error without a hint. `dispatch` requires `issue_number=<N>` (a positive integer, also accepted from `context_file`) for every step. A user file that cannot be read or is not UTF-8 is reported as an L1 error with a hint, never a traceback.

#### Pipeline status (ghdag reply blocks)

LLM steps, `engine run-verified` and workflow `dispatch` finish **stdout** with one top-level ghdag reply block (fenced `ghdag` code): `status: ok` / `status: failed` with `code:` (for example `IMPL_DONE`, `CP2_FAIL`; the design step also returns `DESIGN_NOT_NEEDED` when the Issue's premise does not hold), or `status: wait_quota` with `engines:` and optional `after:`.

### CLI error codes

Usage mistakes exit **2**, failures exit **1**. An upstream `GhdagError` keeps ghdag's own `code`; `fail()` takes the exit status from this table and exits 1 for a code not in it.

| Code | Exit | When |
|---|---|---|
| `UNKNOWN_COMMAND` | 2 | Unknown command or subcommand name |
| `UNKNOWN_ARGUMENT` | 2 | Undeclared option or extra positional argument |
| `MISSING_ARGUMENT` | 2 | Required argument missing (including omitted command or subcommand) |
| `INVALID_VALUE` | 2 | Value shape is wrong (for example a non-integer Issue number) |
| `NOT_FOUND` | 1 | Named object does not exist (andon, body file, config file, template, queue entry, …) |
| `CONFIG_ERROR` | 1 | Resolved configuration fails validation |
| `CONFIG_UNKNOWN_GATE` | 1 | Configuration names a gate that is not registered |
| `CONFIG_UNKNOWN_KEY` | 1 | Unknown key in a strict config section |
| `FAILED` | 1 | External failure (for example forge API error) |
| `CONFLICT` | 1 | Target exists but the operation is not allowed in the current state |
| `READ_ONLY` | 1 | `ISSUESMITH_READ_ONLY` is set and the command is not read-only |

### Exception types

| Type | Module | Bases | Code | Raised when |
|---|---|---|---|---|
| `AcContractError` | `issuesmith.ac_contract` | `IssuesmithError, ValueError` | `INVALID_VALUE` | The acceptance-criteria YAML contract exists but cannot be parsed as a mapping |
| `AndonNotFoundError` | `issuesmith.andon` | `IssuesmithError, KeyError` | `NOT_FOUND` | No unanswered andon has the given id |
| `CommentTrustUnavailableError` | `issuesmith.comment_trust` | `IssuesmithError, RuntimeError` | `FAILED` | The author of a marked comment could not be checked (`viewer.login` or the collaborator permission is unreadable), so nothing is posted on the strength of it |
| `AutoFixIncomplete` | `issuesmith.repair` | `IssuesmithError, Exception` | `FAILED` | A gate's `fix()` ran but violations remain |
| `ChildPlanError` | `issuesmith.verbs.children` | `IssuesmithError, RuntimeError` | `INVALID_VALUE` | Child-plan validation or creation failed with structured violations |
| `CommandStartError` | `issuesmith.gates.command` | `IssuesmithError, RuntimeError` | `FAILED` | The configured lint/tests command or `python_bin_command` launcher could not be started |
| `ConfigError` | `issuesmith.config` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | Invalid `issuesmith.yaml` section, language pack, gate or predicate reference; missing `phases:` or `phases[].handler`; a step in two phases; `review` gate without `steps.<id>.review`. A non-string value for a string key; an unknown `metrics.done_step`, or a `metrics.done_step` list that is empty, has a non-string or blank entry, or names no known step; a `phases[].steps` name not declared under `steps`. A `code=` argument overrides the default (for example `CONFIG_UNKNOWN_GATE`) |
| `ContextHookError` | `issuesmith.context_hook` | `IssuesmithError, ValueError` | `INVALID_VALUE` | Issue YAML metadata failed security validation before context-hook template expansion, including absolute `allow_paths` entries and entries with a `..` segment |
| `DerivedAllowPathsError` | `issuesmith.pr_scope` | `IssuesmithError, ValueError` | `INVALID_VALUE` | `derived_allow_paths_from_result` finds malformed entries |
| `GateBuildError` | `issuesmith.gates` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | A gate cannot be built from its `GateBuildContext` |
| `GateMaterializationError` | `issuesmith.ac_contract` | `IssuesmithError, RuntimeError` | `FAILED` | The temporary `origin/<base>` worktree for gate checks could not be created |
| `GrepError` | `issuesmith.ac_contract` | `IssuesmithError, RuntimeError` | `FAILED` | `git grep` for `greps_must_be_empty` failed with a non-zero exit other than 1 (no matches) |
| `ScopeCheckUnavailable` | `issuesmith.gate_rules.scope_coupling` | `IssuesmithError, RuntimeError` | `FAILED` | A scope coupling or milestone deletion check had paths to verify but `git grep`, `git ls-files` or the base ref could not be read |
| `ScopeMeasureError` | `issuesmith.scope_gate` | `IssuesmithError, RuntimeError` | `FAILED` | `measure_scope` could not list tracked files because `git ls-files` failed |
| `InvalidValueError` | `issuesmith.errors` | `IssuesmithError, ValueError` | `INVALID_VALUE` | A user-facing input or CLI argument value is invalid; malformed metadata or `targets` in an Issue body; an invalid `StepResult` combination of `status`, `retry`, `andon` and `markers`; a missing or malformed leading yaml metadata block |
| `IssuesmithError` | `issuesmith.errors` | `GhdagError` | `FAILED` | CLI or runtime failure with a structured `code`, `message` and optional `hint`; a `code=` argument overrides the default |
| `LabelProjectionError` | `issuesmith.ops.labels` | `IssuesmithError, RuntimeError` | `FAILED` | Label projection failed after `project_issue(..., raise_on_error=True)` |
| `LabelWriteForbidden` | `issuesmith.contract` | `IssuesmithError, RuntimeError` | `CONFLICT` | A step wrote labels while `label_write_guard` is `enforce` |
| `MainHealthError` | `issuesmith.observe.main_health` | `IssuesmithError, RuntimeError` | `FAILED` | The base-branch health check could not run (git, worktree, timeout); state is not updated |
| `ProposalError` | `issuesmith.diagnose` | `IssuesmithError, ValueError` | `INVALID_VALUE` | The andon diagnosis proposal (LLM output) fails deterministic validation |
| `QueueStateBrokenError` | `issuesmith.queue_store` | `ConfigError` | `CONFIG_ERROR` | The queue state file exists but is unreadable, not UTF-8, not JSON, or its top level is not an object; it is not rewritten |
| `QueueStateLegacyError` | `issuesmith.queue_store` | `ConfigError` | `CONFIG_ERROR` | Legacy `halt*` keys in the queue state file; the hint explains how to remove the keys by hand |
| `QueueValidationError` | `issuesmith.queue_store` | `IssuesmithError, ValueError` | `INVALID_VALUE` | Invalid queue request input |
| `ResumeBlockedError` | `issuesmith.andon` | `IssuesmithError, ValueError` | `FAILED` | An andon answer would resume from a step whose upstream has not succeeded, or while the design changed since the worktree was created |
| `RetrySignal` | `issuesmith.contract` | `RuntimeError` | - | Rate limit or quota pause: dispatch writes a `status: wait_quota` reply block and ghdag keeps the task pending |
| `SplitPlanError` | `issuesmith.milestone` | `IssuesmithError, ValueError` | `INVALID_VALUE` | The milestone split plan fails validation (carries `violations`) |
| `TargetChecksError` | `issuesmith.target_checks` | `IssuesmithError, ValueError` | `CONFIG_ERROR` | `.issuesmith/checks.yaml` in the target repository is invalid |
| `TargetSetupError` | `issuesmith.target_checks` | `CommandStartError` | `FAILED` | A declared setup command failed or its stamp file could not be resolved |
| `WorktreeError` | `issuesmith.worktree` | `IssuesmithError, RuntimeError` | `FAILED` | Worktree preparation failed |

### `--json` commands

- A list: `andon list` (records), `doctor` (`{name, ok, detail}` checks), `observe` (events), `labels reconcile`, `preexisting-failures list` (`recorded_at`, `target_repo`, `base_branch`, `issue`, `step`, `test_id`, `file`, `base_commit`, `command`).
- `queue status`: `revision`, `active`, `blocks`, `in_flight`, `stopped`, `plan`, `waiting_deps`, `halted_chains`, `wait_reasons`, `observe_andons` (`{id, kind, summary}`); `blocks` is the only stop signal (an empty list means not blocked). `queue doctor`: `ok`, `orphan_active_order_ids`, `untracked_running_issues`, `stale_in_flight_issues`, `halted_chain_parents`. `queue audit`: `ok`, `purged`, `errors`.
- `engine show`: `state_source`, `roles` (`role`, `engine`, `model`); `engine check`: `ok`, `errors`; `andon auto-answer`: `answers`, `escalations`; `andon diagnose`: `bundled`, `requested`, `failures`; `milestone status`: `parent`, `state`, `stage`, `children`, `next`, …; `deps check`, `config show` and `gate-preflight` print the same JSON with and without `--json`; `--json` makes their errors (including argument errors) JSON. `main-health --json` prints one object: `status`, `sha`, `reason`, `failing`, `checked_at`, `output_tail`, `created_worktree` (`{"status": "disabled"}` when `observe.main_health` is unset). `metrics rework`, `metrics leadtime` and `queue release` print one report object.

#### `paths.metrics` rows

- `requires_repair`: optional `violations`, a list of `{"rule_id", "location", "message"}`. `andon_on_raise_failed` (the `andon.on_raise` command could not be started): `event`, `andon_id`, `issue`, `step`, `kind`, `error`. `verify_check` (from `verify`): `event`, `step`, `issue`, `rule_ids`, `violations`.
- `requires_waived` (the auto-fix round limit waived `base_freshness.behind_base`): `event`, `step`, `issue`, `rule_ids`, `origin` (`requires` or `accepts`), `violations`. `andon_answered`: `action` and `answered_by`, one of `human` (recorded for `--by human`, or for an answer typed at a terminal outside a DAG job without `--by`), `agent`, `rule:<name>` (an `andon.auto_answer` rule) or `observe` (the condition cleared).

## Extending

### Protocols and extension points

- `module.path:attr` names an object in an importable module. `steps.*.requires` accepts it for a host gate (`attr` is a public `issuesmith.gates.GateEntry`; `GateEntry.build(GateBuildContext)` returns a `RequiresGate` whose `check(body: str, labels: list[str]) -> list` reports violations). `GateEntry.input_kind` must be `issue`, `worktree` or `artifact`, and `Violation.severity` must be `fail` or `warn`; a host module whose `GateEntry` has another kind makes `resolve_gate` raise `ConfigError`. `phases[].advance_when` accepts it for a predicate. Built-in predicates are `closing_pr_exists` and `deps_terminal`.
- `steps.<id>.module` names a host-side Python module that implements `run(ctx: StepContext, step: StepConfig) -> StepResult` (types in `issuesmith.contract`). `module` is required unless `check_of` is set.

### Language packs

A language pack holds the words issuesmith reads in Issue bodies and the text it posts to GitHub. `issuesmith.language.EN` is the default; another language sets `language_pack: configs/issuesmith-lang.xx.yaml`.
The pack file is a YAML mapping keyed by `LanguagePack` field names. Omitted fields and omitted `sections` / `messages` keys fall back to `EN`; unknown keys, wrong types and wrong list lengths raise `ConfigError`. The resolved pack is `get_config().language`. The schema is `config schema language-pack`.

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

ghdag's `WorkflowDispatcher` drives workflow timing: label polling, DAG edges, and idempotent phase transitions. issuesmith supplies gates, step helpers, and CLIs that shell templates invoke. A phase advances when its `preconditions` labels are present, `excludes` labels are absent, and every `advance_when` predicate passes. After a step completes, `requires` gates run; auto-fixable violations are repaired in place, while others reject a `check_of` step for a redo or raise an andon. Step label writes go through `forge_guard`; `projection` derives managed labels written only by `ops/labels.project_issue`.

### Step results

A Python step returns a `StepResult` (`issuesmith.contract`). The step does not choose the exit code; `map_step_result` in `issuesmith.ops.dispatch` maps the result to one.

| `status` | Meaning | What the runner does |
|---|---|---|
| `done` | The work is finished | For a step with `check_of`, runs the check (see [Repair loop](#repair-loop)). Otherwise evaluates `requires`, then `accepts`, then writes the reply block for the step's marker and exits 0. More than one marker is an error (`DISPATCH_FAILED`, exit 1) |
| `retry` | The step has to wait (`RetrySignal`) | Adds the `waiting` label, writes a `wait_quota` or `wait_slot` reply block and exits 0 (see [Engine pauses and failures](#engine-pauses-and-failures)) |
| `andon` | A person has to decide | Raises the andon and exits 1 |

An irreversible step whose gate verdicts did not all pass becomes a `broken` andon whatever status it returned. There is no "skipped" status. When the last step of a phase succeeds, the reference line's runner hook (`issuesmith.lines.develop.hooks`) records the phase as done and queues the phase named in `then`. For andons and labels, see [Concepts](#concepts).

### Repair loop

After a step finishes, its blocking violations are handled in this order:

1. Violations marked `auto_fixable` are fixed by Python, in at most 2 rounds. After the second round, `base_freshness.behind_base` is waived and the other ones go on to repair.
2. If the test environment failed (`tests.environment`, `tests.timeout`, `tests.interrupted`), a `blocked` andon is raised. No repair is started.
3. If catching up with the base branch failed, a `decision` andon is raised.
4. If a violation cannot be repaired by editing the branch, a `decision` andon is raised.
5. A step without `check_of` raises a `decision` andon for any violation left after items 1 to 4; it never starts an LLM repair.
6. A step with `check_of` sends the rest to an LLM repair: it rejects its result, and ghdag runs the workflow again from the step named in `redo`.

The redo path stops with a `decision` andon when:

- every violation of an earlier attempt is still there (`repair.oscillation`)
- the number of attempts in a row where the set of violations did not get smaller reaches `repair.max`
- the number of repairs reaches `repair.max` plus the number of violations found at first
- `redo.max` in the workflow is used up

See [`issuesmith.yaml` keys](#issuesmithyaml-keys) for `repair.max` and [Troubleshooting](#troubleshooting) for andon answers.

### One queue tick

`queue tick` works in this order (commands: [`queue` subcommands](#queue-subcommands)):

1. Drop requests for phases that are no longer configured, and add the seed entries.
2. Stop here when `api_brake` is enabled and the GitHub API budget is below `api_brake.min_remaining`.
3. Move milestone chains forward, and move requests between the queue and `waiting_deps`.
4. Read each queued Issue. A request whose Issue does not exist (404) ends as `not_found`.
5. Settle requests that need no run, based on the state of the Issue. When a phase was passed through, the tick ends here.
6. When the queue changed, order the requests by priority. Within one priority, requests waiting 7 days or more come first.
7. Release finished Issues from `in_flight`. A closed Issue is released unless a step process is still running (a running marker without a done marker); its pending steps are ignored. `queue doctor` reports such an entry as stale. Stop here when the queue is empty.
8. Stop here when a block covers the whole queue (`halt`), or when the line is not idle (`pipeline_not_idle`).
9. Check the requests one by one in priority order, and start those that pass.

A request that fails a check waits, and the next one is still checked. The checks run in this order:

| Wait reason | The request waits because |
|---|---|
| `priority_barrier` | it has low priority and a high priority request ahead of it is waiting |
| `window` | its source may only start inside the time window |
| `halt` | a block covers its phase or target repository |
| `engine_paused` | a required engine of its role is paused |
| `slot_full` | the engine has no free slot |
| `issue_fetch_failed` | the Issue could not be read |
| `decision_pending` | the state of the Issue has to be settled first |
| `precondition` | a condition of the phase is not met |
| `deletion_refs` | files to be deleted are still referenced (implementation phase only) |
| `allow_paths_conflict` | its `allow_paths` overlap a running Issue or an open pull request |
| `max_dispatch_reached` | this tick already started `concurrency.max_dispatch_per_tick` requests |

A resumed request skips `decision_pending`, `precondition` and `deletion_refs`. When the tick stops at step 2 or 8, every queued request records `api_brake`, `halt` or `pipeline_not_idle` as its wait reason. The keys `concurrency` and `api_brake` are in [`issuesmith.yaml` keys](#issuesmithyaml-keys).

### Engine pauses and failures

Before an LLM call, the step reads the quota state and leaves out the paused engines of the role. After the call, the failure class decides what happens:

| Case | Result |
|---|---|
| Every engine of the role is paused before the call, or the quota gate refuses the run (`paused`, `draining`, `engine_limit`) | `wait_slot`; no new pause is added |
| Quota exhausted | `wait_quota` for the engine that was used |
| Rate limit found in the error output | The engine is paused for 1 hour and the call is made once more with the other engines of the role; `wait_quota` when none is left |
| `ENGINE_ERROR` | The engine is paused for 10 minutes, then `wait_quota` |
| `ENGINE_ENVIRONMENT_ERROR` | `wait_quota` without a resume time |
| Timeout or another non-zero exit | Not a wait; the step handles the failed call |

With `wait_quota` or `wait_slot` the task exits 0 and ghdag keeps it pending. No done marker is written, so the steps after it do not start and no failure is recorded.

### Modules

| Module | Role |
|---|---|
| `issuesmith` | Package root for the ghdag workflow tools. |
| `issuesmith.__main__` | Entry point for `python3 -m issuesmith`. |
| `issuesmith.ac_contract` | Extract and run the acceptance-criteria YAML contract (`paths_must_exist` and the other keys). |
| `issuesmith.comment_trust` | Decides which marked Issue comments are believed: the token login or a writer; owners of markers pass a classifier. |
| `issuesmith.andon` | Typed stop-the-line signals posted as Issue comment yaml blocks; the posted record class is `AndonRecord`. |
| `issuesmith.body_editor` | Utilities for deterministically editing H2 sections of an Issue body. |
| `issuesmith.branch_reuse` | Locate and record reusable branches from earlier generations. |
| `issuesmith.cli` | Unified CLI behind `python3 -m issuesmith <subcommand>`. |
| `issuesmith.cli_errors` | Shared CLI usage-error contract for issuesmith command modules. |
| `issuesmith.config` | Instance configuration read from `issuesmith.yaml`. |
| `issuesmith.context_hook` | ghdag `context_hook` for issuesmith. |
| `issuesmith.contract` | Canonical contract types and extractors. |
| `issuesmith.dep_extractor` | Deterministic dependency extraction and verification. |
| `issuesmith.design_snapshot` | Design fingerprint recorded per worktree; detects design edits before resume. |
| `issuesmith.diagnose` | Deterministic diagnosis planning: bundle open andons or request one diagnose DAG run. |
| `issuesmith.engine` | Switch and run issuesmith LLM roles. |
| `issuesmith.engine_route` | Pure route construction for (engine, model) candidate lists. |
| `issuesmith.env` | Names and reads the environment variables issuesmith uses (see [Environment variables](#environment-variables)); standard library only. |
| `issuesmith.errors` | Shared exception base for issuesmith runtime failures. |
| `issuesmith.flaky_tests` | Tracking Issues for out-of-scope flaky tests. |
| `issuesmith.forge` | Public re-exports of `ghdag.forge` for host consumers. |
| `issuesmith.forge_api` | Typed entry point for raw REST calls on forge clients. |
| `issuesmith.forge_guard` | Keeps steps from writing labels through the forge. |
| `issuesmith.gate_registry` | Rule-class gate registry types (standard library only; no ghdag dependency). |
| `issuesmith.gate_rules` | Imports every gate rule module so each registers itself in `GATE_REGISTRY`. |
| `issuesmith.gate_rules.ac_complete_rules` | Rules for the `ac_complete` gate: acceptance criteria section and unchecked items. |
| `issuesmith.gate_rules.ac_format_rules` | Rules for the `ac_format` gate: acceptance-criteria YAML format in the Issue body. |
| `issuesmith.gate_rules.allow_paths_forbidden` | Detect allow_paths entries that overlap host `forbidden_pr_paths`. |
| `issuesmith.gate_rules.change_table_scope` | Change-table rows must fall within the YAML allow_paths. |
| `issuesmith.gate_rules.common` | Helpers shared by gate rules: code-region stripping and allow_paths parsing. |
| `issuesmith.gate_rules.deps_format` | Dependencies section format gate: unparsed `#N` refs without forge calls. |
| `issuesmith.gate_rules.design_lint_rules` | Rules for the `design_lint` gate: design section placeholders, vague criteria and change table shape. |
| `issuesmith.gate_rules.migration_plan_rules` | Rules for the `migration_plan` gate: migration procedure and state survey sections. |
| `issuesmith.gate_rules.milestone_consistency` | Detect a sub-issue split plan without the `scope:milestone` label. |
| `issuesmith.gate_rules.milestone_subdesign_rules` | Rules for the `milestone_subdesign` gate: sub-design blocks and dependency inference. |
| `issuesmith.gate_rules.pin_bump` | Reject feature Issues that change dependency pins in pyproject.toml. |
| `issuesmith.gate_rules.scope_breadth` | allow_paths breadth gate. |
| `issuesmith.gate_rules.scope_coupling` | Scope coupling gate: callers, tests and deletion references. |
| `issuesmith.gate_rules.scope_size` | Issue size gate. |
| `issuesmith.gates` | Unified gate public API with the `Verdict` return type. |
| `issuesmith.gates.ac_contract` | Acceptance contract gate: paths, greps_must_be_empty, removed_trees and references_must_resolve on a worktree. |
| `issuesmith.gates.base` | Gate protocol and `ContractInput` for `requires` evaluation. |
| `issuesmith.gates.command` | Configurable lint and tests gates driven by commands in the target repo declaration. |
| `issuesmith.gates.dep` | Dependency gate: wraps dep_extractor.check_dependencies to return unified Verdict. |
| `issuesmith.gates.pr_scope` | PR scope gate: wraps pr_scope.check_pr_diff_scope to return unified Verdict. |
| `issuesmith.gates.review` | LLM review gate for `requires` evaluation. |
| `issuesmith.gates.worktree` | Worktree gates: `external_leak`, `base_freshness` and `publish_diff`. |
| `issuesmith.ghdag_trigger` | Build the `ghdag trigger` argv and cwd from config. |
| `issuesmith.gitcmd` | Run git in a worktree and return the completed process without raising; parse NUL-separated (`-z`) git output into literal paths. |
| `issuesmith.github_api` | `gh`-style wrapper that blocks direct ready-label additions and Issue creation outside the configured repository, then calls `ghdag.github_cli`. |
| `issuesmith.issue_outcome` | Single definition of whether an Issue has finished (close reason only). |
| `issuesmith.language` | Language packs: host-facing vocabulary and GitHub-posted text. |
| `issuesmith.lines` | Bundled reference production lines and file extract helpers. |
| `issuesmith.lines.develop` | Reference develop-line step modules shipped with the issuesmith package. |
| `issuesmith.lines.develop.design` | Run the design LLM step for the reference develop line. |
| `issuesmith.lines.develop.diagnose` | Deterministic diagnosis step for the reference develop line. |
| `issuesmith.lines.develop.hooks` | ghdag runner hooks for the reference develop line (failure record on the Issue). |
| `issuesmith.lines.develop.implement` | Run the implementation LLM for the reference develop line. |
| `issuesmith.lines.develop.no_change` | Decide from git and the JUnit report that listed tests already pass, and keep the record the review step reads. |
| `issuesmith.lines.develop.merge` | Publish, open or find a PR, merge, and finalize the reference develop line. |
| `issuesmith.lines.develop.pin` | Deterministic dependency pin bump step for the reference develop line. |
| `issuesmith.lines.develop.prepare` | Prepare a git worktree for the reference develop line. |
| `issuesmith.lines.develop.publish` | Develop line publish step: push branch and open or reuse a PR. |
| `issuesmith.lines.develop.repair` | Repair step for requires violations in the reference develop line. |
| `issuesmith.lines.develop.review` | Review step: branch freshness check, then review dispatch via requires. |
| `issuesmith.lines.develop.split` | Create child Issues from a milestone split plan (reference develop line). |
| `issuesmith.lines.develop.verify` | Verify step placeholder; gates run via dispatch requires. |
| `issuesmith.mcp` | MCP tool registry for issuesmith, served over stdio by ghdag.mcp.McpServer. |
| `issuesmith.merge` | Reusable merge helpers for issuesmith consumers. |
| `issuesmith.metrics_events` | Centralized metrics JSONL event writers. |
| `issuesmith.metrics_leadtime` | Aggregate lead-time and wait metrics from queue and execution logs. |
| `issuesmith.metrics_rework` | Aggregate rework metrics from `paths.metrics` and optional ghdag audit. |
| `issuesmith.milestone` | Milestone chain automation and split-plan helpers. |
| `issuesmith.observe` | Pipeline observation layer. |
| `issuesmith.observe.dag_state` | Read DAG liveness from `exec.jsonl` and done/running markers. |
| `issuesmith.observe.events` | Typed observe event definitions. |
| `issuesmith.observe.jsonl` | Exec idempotency-key parsing for the observer. |
| `issuesmith.observe.main_health` | Base-branch health check. |
| `issuesmith.observe.policy` | Evaluate events into actions and execute actions. |
| `issuesmith.operations` | Operations table: CLI commands and whether each is offered over MCP. |
| `issuesmith.ops` | Operational commands behind the CLI. |
| `issuesmith.ops.dispatch` | Live re-render runner for shell dispatch bodies. |
| `issuesmith.ops.doctor` | `issuesmith doctor`: `requires` chain validation for `StepConfig.requires` and `input_kind`. |
| `issuesmith.ops.labels` | Phase and attention label projection and reconciliation. |
| `issuesmith.ops.preflight` | Runtime environment health check to run before driving the pipeline. |
| `issuesmith.ops.publish` | Deterministic publish helper. |
| `issuesmith.ops.redo_check` | Ghdag redo helpers: environment, check steps, and result sections. |
| `issuesmith.ops.rehearse` | Rehearse check_of step flows against a temporary forge and worktree. |
| `issuesmith.ops.tick` | `issuesmith tick --all`: one pass of the periodic commands over every line. |
| `issuesmith.ops.version_bump` | Deterministic `pyproject.toml` version bump; the `version-bump` command is its only caller. |
| `issuesmith.pins` | Pin version reading from pyproject.toml text. |
| `issuesmith.pipeline_comments` | Pipeline comment filter for issuesmith. |
| `issuesmith.pr_scope` | PR diff scope gate: allow_paths and `forbidden_pr_paths` check. |
| `issuesmith.preconditions` | Config-driven phase advance predicates. |
| `issuesmith.preexisting_failures` | Stdout blocks and JSONL records for tests failing on the base branch. |
| `issuesmith.projection` | Pure label projection: issue state to managed label set. |
| `issuesmith.queue` | Queue CLI: enqueue, triage and dispatch. |
| `issuesmith.queue_decision` | Deterministic gates and ordering for issuesmith queue. |
| `issuesmith.queue_store` | Queue store: JSONL requests, state and exclusive lock. |
| `issuesmith.quota_gate` | GitHub API rate-limit brake. |
| `issuesmith.recovery` | Plan recover vs redispatch and execute operator commands. |
| `issuesmith.repair` | Requires evaluation and repair orchestration for completed steps. |
| `issuesmith.resume` | Central resume entry point. |
| `issuesmith.resume_findings` | Review findings carried into a resumed `implement` step; redo count reset on resume. |
| `issuesmith.rule_ids` | Normalize legacy host rule ids to concept names. |
| `issuesmith.schemas` | Bundled JSON Schemas for issuesmith configuration files. |
| `issuesmith.scope_gate` | Reusable allow_paths scope measurement for issuesmith consumers. |
| `issuesmith.step_tier` | Declarative step tier: design_doc (issue body) or pr_diff (PR metrics). |
| `issuesmith.step_verify` | Declarative step verify: design_doc checks via the shared gate bundle. |
| `issuesmith.target_checks` | Load target-repo lint and test commands from `.issuesmith/checks.yaml`. |
| `issuesmith.targets` | Multi-target Issue model. |
| `issuesmith.task_failure` | Machine-readable task failure records in Issue comments. |
| `issuesmith.verbs` | Public verb API for step implementations. |
| `issuesmith.verbs.children` | Child-issue verbs: split plan, create, validate, allow_paths widen. |
| `issuesmith.verbs.finalize` | cleanup_worktrees / cleanup_branches / close_issue / merge result verbs. |
| `issuesmith.verbs.merge` | `find_pr`, `merge_state` and `merge_pr` verbs. |
| `issuesmith.verbs.publish` | `publish_branch` verb. |
| `issuesmith.verbs.worktree` | `prepare_worktree` verb: public worktree orchestration. |
| `issuesmith.worktree` | Reusable git worktree helpers for issuesmith consumers. |

## Troubleshooting

| Symptom | Cause | Command to run |
|---|---|---|
| `non-repairable gate violation in step prepare` (`design_lint`, `ac_format`, `scope_breadth`, …) | The Issue text breaks a `prepare` gate; these are not repaired automatically | Fix the Issue body, then `python3 -m issuesmith andon answer <id> resume` |
| `pr_scope` andon on `verify` | The change touches files outside `allow_paths` | `python3 -m issuesmith andon answer <id> widen:<files>` (resumes the step the andon names, or the first failed upstream step), or edit `allow_paths` in the Issue body and answer `resume` |
| `task.failed` andon | A task exited non-zero. `facts.failure_class` and `facts.stderr_tail` hold the class and the last stderr lines; the failure comment and its record hold the same tail. Known secret formats (private keys, GitHub tokens, `sk-` API keys, AWS access key ids, `x-access-token` URL credentials) are replaced by `[REDACTED:<name>]` before the tail is stored. The cause is `line_defect` when the tail has `error[CONFIG_ERROR]`, `error[CONFIG_UNKNOWN_KEY]` or `error[CONFIG_UNKNOWN_GATE]`, `transient` when all engines are paused (`All engines paused for role` or `cause=route_empty`), and `unknown` otherwise | Fix the configuration, or wait for the engines and `python3 -m issuesmith resume <issue> --from <step>` |
| `repair.gave_up` andon with cause `base_failure` | Every violation is a test that already fails on the base branch (`facts.base_failure_test_ids`, from the pre-existing failure records), so editing the Issue does not help | Fix the base branch first (open an Issue in a supported repository), then resume; agents do not answer it |
| `implement.no_commit` andon with a `widen:<files>` option | The implement reply asked for files outside `allow_paths` and made no commit | `python3 -m issuesmith andon answer <id> widen:<files>` (resumes `implement`, or the first failed upstream step), or configure an `andon.auto_answer` rule for `implement.no_commit` |
| `implement.no_commit` andon with `no-change check refused: <reason>` | The issue lists `repairs_tests`, the implement step made no commit and the check did not pass. `worktree has uncommitted changes`: commit or remove the changes. `review findings are pending`: fix the findings. `fetch of origin/<base> failed` / `base moved`: fix the remote or rerun from a worktree at the base. `no JUnit report configured in .issuesmith/checks.yaml` / `JUnit report not readable` / `test command could not start` / `timed out` / `interrupted`: fix the test declaration or command. `still failing`, `skipped`, `missing from report` (with test ids): the test is not repaired; implement the fix or correct `repairs_tests` | Act on the reason, then `python3 -m issuesmith resume <issue>` |
| `requires evaluation failed after N repair(s) in step verify` | The redo check on `verify` found no progress or reached its safety limit (`steps.verify.repair.max`, `2` in the extracted config). `requires evaluation failed after redo limit in step <step>` means ghdag's `redo.max` in the workflow was used up. When the redo result cannot be read (no result path, missing file, no usable redo section, or no step in it), the summary ends with `the redo result could not be read (<reason>)`, `facts.redo_result` holds the code (`no_result_path`, `result_missing`, `no_redo_section` or `no_step`), and the options are what `redesign_options(step)` returns plus `reject`; no second andon is raised while an andon label is open | Fix by hand, then `python3 -m issuesmith andon answer <id> resume_from_verify` |
| Rule `prepare.stale_base_conflict`, `p0.base_rebase_conflict` or `base_freshness.rebase_conflict` | Rebasing the branch onto `origin/<base>` conflicted on `prepare`, on repair, before a resume or on `verify` | Rebase by hand in the worktree, then answer the offered `resume_from_<step>` |
| Resume stops and names `resume <issue> --rebuild`; the only andon answer offered is `design_changed` | Design or Acceptance Criteria edited after `prepare` recorded them in `issuesmith-design.json` | `python3 -m issuesmith andon answer <id> design_changed` or `python3 -m issuesmith resume <issue> --rebuild`; deletes the worktree and the branch, local and remote. Other resume answers are refused with `error[FAILED]` naming `design_changed` |
| `implement.findings_unaddressed` after a resume | The resumed `implement` step left the head of the rejected review unchanged | Read the findings in the andon summary, fix them by hand or answer `resume_from_implement` again; a resume re-sends the findings and restarts the redo count |
| `design.not_needed` andon | The design step searched the code and found the target unused, so the Issue may not be needed. The Issue body is left unchanged | `python3 -m issuesmith andon answer <id> reject` (close the Issue), `premise_confirmed` (proceed as written; reruns design without the premise check) or `resume_from_design` (rewrite the Issue first, then design runs again with the check). Agents never answer it |
| An andon answer, record, note or other marker comment is ignored; the log says `comment trust: ... skipped` | The author is neither the token login nor an account with write permission, or the token cannot read `viewer.login` / the collaborator permission (`permission_unreadable`, `token_login_unreadable`) | Give the account write permission, answer with `python3 -m issuesmith andon answer <id> <action>`, or let the token read `viewer.login` and `repos/<owner>/<repo>/collaborators/<login>/permission` |
| The design itself is wrong | The design phase produced the wrong plan | `python3 -m issuesmith andon answer <id> redesign` (offered on steps after the design phase) |

## Versioning and compatibility

issuesmith follows `0.Y.Z`: a `Y` bump may change or remove public API, a `Z` bump does not. The names in the [Public API](#public-api) table are the supported surface. Bundled reference-line step modules and the files under `issuesmith.lines.*/files/` may change in `0.Y.0` releases; breaking changes are listed in [CHANGELOG.md](./CHANGELOG.md).

No symbols are deprecated; retired interfaces are listed in [CHANGELOG.md](./CHANGELOG.md).

## License

MIT (SPDX `MIT`). See [LICENSE](./LICENSE).
