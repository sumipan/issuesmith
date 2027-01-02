# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## Unreleased

### Added

- language pack: message `policy.main_red_no_halt_phase` (shown by the `main_red_halt_phase` andon).
- language pack: messages `queue.dispatch_failed` and `queue.resume_failed` (comments posted when a queue start or resume fails).
- implement, review, merge: an issue can list tests it repairs with the metadata key `repairs_tests`. When the implement step makes no commit, it runs the listed tests with the `.issuesmith/checks.yaml` command and finishes without a change only if every test passes on a clean worktree at `origin/<base>`; review then passes the empty diff and merge closes the issue. Otherwise `implement.no_commit` names the refusal reason. `issuesmith.gates.command.read_junit_outcomes` returns the per-test outcome of a JUnit report.
- metrics: metrics.done_step accepts a list of step ids; metrics rework and metrics leadtime count a completion under any listed name, and entries other than the first known step may be former step names.
- cli: `--json` for `deps check`, `config show`, `gate-preflight` and `main-health`; with it their errors, including argument errors, are JSON on stdout. `main-health --json` prints one object (`status`, `sha`, `reason`, `failing`, `checked_at`, `output_tail`, `created_worktree`). `answer_from_comment` (`issuesmith.andon`) and `plan` (`issuesmith.queue`) are listed in the README Public API table.

### Fixed

- observe: a terminated-DAG andon that failed to be raised is forgotten and its task uuid is not marked seen, so it is raised again on the next run.
- observe: the red-main halt targets each phase that holds the `metrics.done_step` steps instead of a fixed `phase:develop`; with no such phase it raises a `main_red_halt_phase` andon instead of a halt that matches nothing.
- observe: the reopen-guard comment for an unstarted task is posted once per task instead of on every run (new ledger field `observe_guard_commented`).
- observe: the reopen-guard comment of a terminated DAG is also posted once per task uuid.
- queue: a malformed `blocks` entry (not a list, not an object, or an object with a bad `kind`, `scope` or `until`) is no longer dropped or raised from `snapshot()`; it becomes a `kind=malformed`, scope `all` block that stops dispatch and shows in `queue status`, and saves keep the stored value unchanged.
- queue: a failed ghdag redispatch or a failed resume completes the request as `failed`, frees the slot, puts the phase back, comments on the Issue once, and is no longer reported as dispatched.
- queue: the in-flight entry and the outcome are recorded before the "dispatched" comment; a comment failure is retried on later ticks (`pending_comment`) and no longer ends the tick.

### Changed

- validation: `Violation`, `GateEntry` and `QueueBlock` now reject invalid values when constructed. `Violation.severity` must be `fail` or `warn`, `GateEntry.input_kind` must be `issue`, `worktree` or `artifact`, and `QueueBlock.scope` / `until` must use the block forms (`all`, `phase:<name>`, `repo:owner/name`; `until` null or an ISO 8601 time with a timezone). `resolve_gate` turns a bad host `GateEntry` into `ConfigError`. Migration: values that could be constructed before (another severity, an unknown input kind, a malformed scope or `until`) now raise `InvalidValueError` / `QueueValidationError`; use `fail`/`warn`, one of the three input kinds, and the block forms.
- scope gates: a check that had something to verify but could not read the clone or git now reports a `warn` violation instead of passing silently: `scope_coupling.root_unavailable`, `scope_coupling.git_unavailable`, `milestone_subdesign.deletion_check_unavailable`, `scope_breadth.measure_failed`, `scope.measure_failed`, `allow_paths_forbidden.metadata_unreadable`. `measure_scope` raises `ScopeMeasureError` when `git ls-files` fails, `check_scope` returns a failed verdict (`scope not measured`), and the git helpers of `scope_coupling` raise `ScopeCheckUnavailable`. `deletion_references_for_body` logs a warning and returns `{}` when the check cannot run (`deletion_references_checked` raises)
- ac_contract gate: now runs `removed_trees` (against the worktree `HEAD`) and `references_must_resolve`; malformed values and unreadable YAML sources are violations; `run_checks` fails `removed_trees` when `git ls-tree` fails (for example a missing `base_ref`). Issues that passed before can now fail
- ac_complete, review ticking, ac_format and dependency references: counting, ticking and reading now cover items below `###` subheadings and `*` bullets. Issues that passed before can now fail

### Breaking

- comments: the line believes a comment with one of its markers (andon record, answer and note, result, pipeline branch, consolidation) only when its author is the login of the line's token or has `admin` or `write` permission on the Issue repository; on the local forge only the author `local`. This covers every reader: `andon list`/`answer`/`note`, `answer_if_open`, auto answers, closed-andon rows, the premise check, open andon kinds on task start, `observe`, `labels reconcile`, and the result, pipeline branch and consolidation readers. Skipped comments are logged; when the token login or a permission cannot be read, nothing is posted on the strength of the unreadable comments (`CommentTrustUnavailableError`). The token must read GraphQL `viewer.login` and `repos/{owner}/{repo}/collaborators/{login}/permission`; a GitHub App installation token cannot read `viewer`. Migration: give write permission to accounts that answer by comment, or answer through the CLI with the line's token.
- dispatch: a step without `check_of` no longer runs the `repair` step inside the task. A blocking violation left after the automatic fixes raises a `decision` andon. `steps.<id>.repair` on a step without `check_of` fails with `ConfigError`. Migration: move the gates to a step with `check_of: <maker>` and add a `redo:` entry to the workflow; remove `repair` from steps without `check_of`.
- Removed the lane ledger: the `lanes check` command, the `issuesmith.lanes` module, the MCP tool `issuesmith_lanes_check`, the `paths.lanes` config key, the `lanes-ledger` schema (`config schema lanes-ledger`) and the `lanes check --apply` step of `tick --all`. A config that sets `paths.lanes` now fails with `CONFIG_UNKNOWN_KEY`. Migration: remove `paths.lanes` from the config, delete the ledger file, and add Issues with `queue enqueue`.
- `andon answer` refuses an action that is not offered, not a documented form and not the action of a matching `andon.auto_answer` rule (`INVALID_VALUE`; nothing is posted). `phases` with a duplicate `name` and a negative `observe.main_health.timeout_seconds` now fail with `ConfigError`. `allow_paths` entries that are absolute or contain a `..` segment are refused. Migration: fix the action, rename the phase or the timeout, and use repository-relative paths.
- config: `redo_on_conflict` is removed. Migration: use `conflict: reject`.
- config, engine: a step with neither `module` nor `check_of` fails with `ConfigError` (`steps.<id> has neither module nor check_of`); the `engine run-guarded` subcommand, its `engine_run_guarded` operation and `issuesmith.verbs.run_guarded` are removed. Migration: set `steps.<id>.module` to a Python module with `run(ctx, step)`.
- queue: `queue migrate` is removed. `QueueStateLegacyError` still stops on legacy `halt*` keys. Migration: edit the state file by hand as the error hint says.
- config, queue: `milestone_chain.mode` is removed; `queue status` and `queue doctor` no longer return `waiting_split` and `waiting_split_issues`. Migration: set `milestone_chain.enabled: true`.
- config: `paths.night_state`, `steps.<id>.andon_when`, `repair.push` and `andon.diagnose.on_proposal` are removed and refused as `CONFIG_UNKNOWN_KEY`. Migration: none; delete the keys.
- gates: the `scope` gate (`issuesmith.gates.scope`) is removed. Migration: use `pr_scope` and `scope_breadth`.
- api: unused public functions are removed. `issuesmith.scope_gate`: `format_comment`, `record_p0_trip_metric`. `issuesmith.gates.worktree`: `is_external_target`. `issuesmith.pr_scope`: `check_pr_scope_with_derived`. `issuesmith.verbs.children`: `widen_allow_paths`. `issuesmith.worktree`: `fetch_base_with_retry`, `github_client`. Migration: none; nothing in the package calls them.
- cli: the `convert-to-milestone` command and the module `issuesmith.convert_to_milestone` are removed. `ensure_milestone` is now in `issuesmith.milestone`. Migration: to move an Issue back to the milestone path, add the configured `milestone_label` to it and requeue the design phase with `issuesmith queue enqueue --issue N --phase <design phase>` or `issuesmith resume N --phase <design phase>`.

### Fixed

- milestone chain: a child list or dependency that cannot be read (for example a 502) no longer halts the chain or posts a comment; the tick is skipped with a warning and retried on the next tick, and only a dependency that answers 404 reports `V4 dependency #N not found`; `verbs/children.validate_children` also returns a violation for a dependency check that could not be completed
- milestone chain: dependencies on Issues numbered below 100 are accepted; `create_child` refuses a row that depends on a plan row without an Issue yet, and a plan row number equal to an Issue number no longer changes the dependencies of a child
- milestone chain: a child removed with `queue dequeue` (CLI or MCP) is not queued again by later ticks until it is queued with `queue enqueue`; drops by the tool, `rejected` and `skipped` keep the current behaviour
- develop merge: when no check is registered after the grace polls, the step checks whether the repository runs checks on pull requests (recent closed pull requests, else workflow files with a `pull_request` trigger); if so it keeps waiting and raises `merge.pr_checks_timeout` ("no check was registered") instead of merging, and raises `merge.pr_checks_error` when that cannot be read
- tests gate: failures are compared by full test ID including parameters, so a newly failing parameter of a test is no longer counted as pre-existing because another parameter fails on the base branch; the diagnostic rerun compares parameters the same way
- recovery: `frozen_orders_for_issue` matches the whole Issue number in order files, so the order and worktree of Issue 123 are no longer used for Issue 12
- task failure comment, record and `task.failed` andon: known secret formats in the stderr tail (private keys, GitHub tokens, `sk-` API keys, AWS access key ids, `x-access-token` URL credentials) are replaced by `[REDACTED:<name>]` before the tail is cut and stored
- final rejection: when the redo result cannot be read (no result path, missing or non-UTF-8 file, no usable redo section, no step), a `repair_limit` andon with `facts.redo_result` is raised instead of nothing; the hook no longer raises
- engine: the `review` role no longer passes `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_REPOSITORIES` or `GITHUB_REPOSITORY` into the LLM child process
- redo check (`run_check`): the gates are evaluated again after an auto-fix changes the worktree (for example a rebase onto the base branch), including the `requires` gates when the change happened in the `accepts` phase, so a pass or a rejection always describes the final tree; auto-fix rounds stay capped by `MAX_AUTO_FIX_ROUNDS` across restarts
- andon answer: answering one andon keeps the andon label while other andons of the Issue are still open (same kind, other kinds, and external namespaces)
- labels reconcile: Issues whose comments cannot be read, or whose andon label listing failed, are left unchanged (with a warning) instead of losing their andon label under `--fix`
- andon auto-answer: a failed resume after an automatic answer is recorded as a `resume_failed` escalation, logged as an error and commented on the Issue; the text output shows the reason
- pr_scope: deleted files and the old path of a rename are checked against `allow_paths`; an unreadable `origin/<base>` raises an error in `changed_files`, `pr_scope`, `external_leak` and `base_freshness` instead of reading as "no changes"
- base_freshness: a failed `git rev-list` raises an error instead of reading as 0 commits behind
- external_leak: also detects GitHub (`gho_`, `ghs_`, `github_pat_`), Slack, Google API, `sk-ant-`, `sk-proj-` and shorter `sk-` keys, private key blocks and `x-access-token:<token>@` URLs
- develop merge: the step only merges the pull request opened from the issue's own branch; pull requests from other branches are no longer taken by title or body mentions, and `find_pr` matches issue numbers in titles on a digit boundary
- design fingerprint and design lint: `*` checkboxes are treated like `-`
- children: creating child Issues stops when the existing child list cannot be read, so no duplicate children are created

## 0.248.4 - 2027-01-02

### Fixed

- review: findings written as unquoted YAML `problems` items are read up to the end of the line, so text after ` #` is no longer dropped; an item continued on the next line gets the reply-retry instead
- review: read unquoted problems items literally so text after a hash is kept

## 0.248.3 - 2027-01-01

### Fixed

- scope_coupling, changed-files / pr_scope, publish commit selection, ac_contract and version_bump: git path output is read with `-z` through `issuesmith.gitcmd` parsers, so file names with non-ASCII characters are no longer seen in quoted octal form (a referrer in `allow_paths` was rejected by `scope_coupling.deletion_reference_uncovered`; such files were dropped from changed files and the publish commit)
- publish: a `git rebase` that git refuses (for example a dirty tracked file outside `allow_paths`) is no longer reported as success; `ensure_rebased` returns `DIRTY_WORKTREE` or `REBASE_CONFLICT` and leaves uncommitted changes untouched
- pr_scope, merge: the `Refs #N` marker in a pull request body no longer matches a longer issue number (`Refs #7` vs `Refs #70`); new public helper `pr_scope.body_refs_issue`
- queue: `QueueStore.replace_order` rejects request ids that no request has
- develop hooks: `on_task_rejected` logs `[develop_hooks] config load failed` and returns when the runner config cannot be loaded, instead of raising
- ac_contract: a URL under a contract `key_path` is no longer checked as a file reference
- core: stop reporting refused rebases as success and tighten four lookups
- gitcmd: read git path output with -z so non-ASCII names stay literal
- publish: use a separate name for split staged paths so the type checks
- gitcmd: skip binary-match lines in grep -z parsing without merging records

## 0.248.2 - 2026-12-31

### Added

- review dispatch: stop before the review engine with the andon `review.empty_diff` (blocked) when the branch has no diff against the base, and `review.diff_failed` (broken) when `git diff` fails; the empty-diff andon records the branch, HEAD and base commits. When the change is already on the base branch, close the Issue without merging with `python3 -m issuesmith resume <issue> --from merge --mark-done review`.
- review: raise model_unavailable andon when the review engine refuses its model
- review: stop before the review engine on an empty or failed diff
- config: reject phases[].steps names not declared under steps

### Changed

- config: `load_config` rejects a name in `phases[].steps` that is not declared under `steps`. Migration: a config that used to load can now fail with `ConfigError`; declare the step under `steps`, or fix the misspelled name.
- target_checks: print the output tail of a failed setup run before retrying it
- cleanup: remove nine uncalled functions and their dead-only tests

## 0.248.1 - 2026-12-30

### Added

- `engine.run_guarded_result` and `engine.GuardedRun`: like `run_guarded_output`, with the failure class, engine and model.
- Bundled JSON Schemas for the lanes ledger (`lanes-ledger`), `.issuesmith/checks.yaml` (`target-checks`), language packs (`language-pack`) and Issue YAML metadata (`issue-metadata`), next to `issuesmith-config`.
- `config schema` and the MCP tool `issuesmith_config_schema` take an optional `name` to print any bundled schema; an unknown name is a `NOT_FOUND` error whose hint lists the names. Without a name the output is unchanged.
- `ISSUE_METADATA_KEYS` in `issuesmith.context_hook` lists the Issue metadata keys the schema describes.
- schemas: add schemas for lanes ledger, target checks, language pack and Issue metadata
- cli: let config schema print any bundled schema by name
- config: reject non-string values and unknown metrics.done_step at load
- target_checks: retry a failing setup command once before raising

### Changed

- A failing target `setup` command is run a second time (after a short wait) before `TargetSetupError` is raised, so one bad response from a package index no longer stops the step. A timeout or a command that cannot be started is not retried. The error message now says `after 2 attempts` and carries the output of the last run.
- A review engine refused for an unavailable model raises `review.<step>.model_unavailable` (cause `line_defect`, naming the engine, the model and `engines.<role>`), with no default, agent or automatic resume. Other engine failures keep `review.<step>.engine_error`.
- The minimum ghdag version is now 0.169.0, the first release whose `ghdag.github_cli` prints coded `error[CODE]:` lines. The not-found hint of `issuesmith gh` depends on them.
- `load_config` rejects a mapping, list or number where a string key is expected (for example `repo`, `paths.*`, `terminal_labels[i]`, engine pairs, step and phase names) with a `CONFIG_ERROR` that names the key path, instead of storing its text form. It also rejects a `metrics.done_step` that no step or phase runs, with a "did you mean" hint. Migration: write plain strings, quote numbers (for example model `"4.7"`), and fix the step name named in the error.
- The `issuesmith-config` schema now types `steps.*.module` and `metrics.done_step`, requires `engines.*.heavy` / `light` to be lists of `[engine, model]` string pairs, and declares `forbidden_pr_paths_except` as a list of glob patterns, as the loader reads it.
- andon: take the named issue number from the resume target parse
### Fixed

- A resume whose catch-up rebase onto the base branch conflicts now keeps a branch that is not on the remote and raises an andon, instead of resetting it to the base branch.
- `andon answer` refuses `resume`, `resume_from_<step>`, `premise_confirmed` and `widen:<files>` when the design changed since the worktree was created: nothing is recorded, the andon stays open, and the error names `design_changed`. An andon that was already answered is refused with `Andon already answered`, and two answers to the same Issue on one machine are serialized so only one resume runs.
- andon: refuse resume answers while the design changed and a second answer to the same andon
- andon: report an already answered andon when the label is gone
- schemas: accept the values the ledger and Issue metadata loaders accept
- resume: keep a local-only branch when the catch-up rebase conflicts

## 0.248.0 - 2026-12-29

### Changed

- The `implement` step moves wip commits left at the branch tip by an interrupted run back into the working tree before the LLM runs, so a resumed run no longer stops with `implement.no_commit` when the work was already preserved.
- remove runtime task-record artifact
- timestamps: parse Z-suffixed timestamps without rewriting to +00:00
- remove stray task record from branch
- labels: remove unused run_hygiene and its helpers
- gate: remove unused ac_complete_entry and design_lint_entry modules
- dead-code: remove ten unused names and their orphaned helpers
- merge: remove unused merge polling, post-merge pytest and companion helpers
- core: remove unused constants and helpers
- dead-code: remove twelve unused names and their orphaned helpers
- worktree: remove unused cross-repo and milestone helpers
- dead-code: remove eight unused post-merge and rule-id functions
- gate-rules: share metadata path readers through gate_rules.common
- gitcmd: share one run_git helper across five modules
- develop: share step helpers in one internal module
- readme: reorder sections and drop repeated and historical text
- readme: rewrite intro, status, installation and quick start to match the code
- readme: split concepts into term table and flow, add troubleshooting table
- readme: rewrite configuration section to match schema and code
- readme: shorten configuration section by merging rows and prose
- readme: restore per-variable, per-key and after_issue_edit rows in configuration tables
- readme: rewrite CLI Reference and Error Reference to match the source
- readme: rewrite second half and llms.txt from the source, check llms anchors
- readme: shorten the Extending section to fit the line limit
- env: move rehearse environment restore into env.snapshot
- develop: read exec.jsonl with read_jsonl and log hook failures
- contract: list shared names in __all__ and drop SUB_HEADER_RE
- config: align __all__ with imported names and restore cache after rehearsal
- api: list cross-module names in __all__ and rename private imports
- io: read JSONL through ghdag.io instead of local line loops
- children: reuse milestone child-listing helpers instead of private copies
- readme: cut the Public API table from 107 names to 39
- cleanup: remove functions that have no caller
- readme: state when andon answer requires --by
- readme: correct watch directory and version bump descriptions
- readme: correct accepts, version-bump and gate_rules references
- observe: remove event types that no code creates
- readme: explain labels, andon causes, milestones and the periodic pass
- readme: describe step results, repair loop, queue tick and engine pauses
- rehearse: select the local forge from .ghdag/config.yml instead of environment variables
- note upstream resume for implement.no_commit widen answers

### Fixed

- A `widen:<files>` answer is no longer refused when an upstream step has not succeeded: it adds the files and resumes from the first failed upstream step (like `resume_from_<step>`). `actions[]` of `andon list --json` no longer offers a `widen:` answer that cannot be resumed, and the failure hint names the step used.
- develop-line: set metrics.done_step in bundled config
- metrics: report rework and leadtime errors through the CLI error contract
- queue: stop printing doctor ok after forge failure and add hints
- cli: report GhdagError as error line instead of traceback
- cli: report missing subcommand for bare deps as MISSING_ARGUMENT
- contract: take change-table path from the first code span
- repair: catch up to base before the LLM and push with a lease
- labels: stop reading the config at import time
- resume: print error codes and hints for resume failures
- cli: print usage for --help on commands that ran or failed instead
- andon: report unknown andon id as error[NOT_FOUND] instead of a traceback
- cli: print hints for verify input errors and queue dequeue/enqueue errors
- targets: raise InvalidValueError with hints for malformed targets
- cli: register READ_ONLY in ERROR_EXIT statically and test the table
- comments: validate comments shape and log comment fetch failures
- queue: fail on a broken queue state file instead of reading it as empty
- review: carry review context in a file and raise an andon for unretried task failures
- resume: carry review findings into the resumed implement step and restart the redo count
- resume: satisfy mypy for the default downstream walker
- dispatch: turn a pause during the redo repair into a wait reply
- lanes: raise ConfigError for wrong workflows and high_labels shapes
- step_tier: narrow body_file type before open
- cli: restore full os.environ after rehearse check-steps payload
- resume: use configured workflow name and exec_jsonl directory for frozen orders
- docs: restore README table rows overwritten by __all__ lists
- docs: restore andon and queue overview rows in README
- affected-tests: launch pytest console script and collect the whole suite
- andon: apply the widen restriction to every implement.no_commit andon
- resume: release the in-flight slot on raised failures and keep the original exit code
- develop: park an unadmitted prepare on open dependencies and copy named parent sections into split children
- dispatch: type the park origin as the requires/accepts literal
- tests: drop unused import in redo flow test
- develop: leave untracked and git-ignored files out of widen candidates
- observe: do not raise dag_terminated for a task that an andon answer ended
- observe: satisfy type check for andon answer issue lookup
- preconditions: report an unreadable PR list in closing_pr_exists
- merge: clean up worktree and branch when paths.worktrees_dir is not the default
- queue: refuse config default queue paths inside the installed package
- andon: keep unanswered andon labels, report failed widen, release closed in_flight
- engine: use current_config_path for config discovery
- logging: warn when swallowed forge and metrics errors change a result
- cli: print lanes, milestone status and rehearse failures as JSON errors with --json
- engine: check every route engine's command and heavy models in engine check
- engine: report an unreadable design reply block as its own andon
- engine: do not report the repair step as missing from the workflow in engine check
- observe: ignore captured ERROR log lines as failing tests in main-health
- cli: report unreadable or non-UTF-8 user files as coded errors with hints
- cli: avoid reusing hint variable with a different type in main
- cli: check dispatch issue_number up front, report missing templates, and hint on gh not-found
- version-bump: fail with NOT_FOUND when worktree or pyproject.toml is missing
- andon: resume a blocked widen answer from the first failed upstream step
- andon: pass an empty list when widen blockers are unavailable
- implement: move wip commits at the branch tip back into the working tree before the LLM runs

### Breaking

- The `version` section of `issuesmith.yaml` (`version.policy`) was removed because it had no effect. Delete the `version:` section from the config; otherwise loading fails with `CONFIG_UNKNOWN_KEY`.
- The old rule ids `b1_ac_format`, `b1_migration`, `b1_milestone_subdesign` and `b1_verify` (also as prefixes such as `b1_verify.x`) are no longer translated. Use `ac_format`, `migration_plan`, `milestone_subdesign` and `step_verify`. `steps.<id>.andon_when`, the keys of `metrics.cause_targets` and `andon.auto_answer[...].match.rule_id` now raise `ConfigError` with a hint that names the new id. `RULE_ID_ALIASES` and `normalize_rule_id` were removed from `issuesmith.rule_ids` together with the `DeprecationWarning`. Old ids inside metrics rows that were already written are no longer mapped to targets.

### Changed

- `version-bump` now fails with `NOT_FOUND` (exit 1, nothing on stdout) when `--worktree` does not exist or has no `pyproject.toml`, instead of reporting a Z skip with exit 0. Callers that ran it on repositories without `pyproject.toml` must check for the file first.
- The local forge settings belong in `.ghdag/config.yml` (`forge: local`, `forge_root`) instead of `GHDAG_FORGE` / `GHDAG_FORGE_ROOT`. Extracted workflows no longer pass those two variables in `env_passthrough`, the README Quick Start writes the file, and `queue doctor` hints at it. `rehearse check-steps` runs in a temporary working directory with its own `.ghdag/config.yml` and stops with an error if the process environment selects another forge. Known limit: a process started in another working directory (for example an engine with `--cwd <worktree>`) reads `.ghdag/config.yml` of that directory.

### Added

- A design reply that ends with an unreadable reply block (for example `status: success`) raises the blocked andon `design.reply_invalid` with the parse error, instead of `design.declined`. Its cause is `transient`. The design prompt now says to end without a reply block when the design is written.
- `main-health --rerun` runs the health command even when the base commit equals the saved state.
- Open andons that belong to no Issue (`main_red`, `github_api_low`) are listed by `andon list` (with `issue: 0` and no actions) and by `queue status` (`observe_andons`). They disappear when the condition clears; `andon answer` refuses them.
- Both repair oscillation andons (requires loop and redo check) have the rule id `repair.oscillation`, so an `andon.auto_answer` rule can match them. `facts.rule_ids` still lists the violation rule ids.
- The cause `base_failure` for a `repair.gave_up` andon whose violations are all tests that already fail on the base branch (`facts.base_failure_test_ids`). Its `fix_kinds` is `fix_line` and no agent answers it.
- The `task.failed` andon has the facts `failure_class` and `stderr_tail`. Its cause is `line_defect` for `error[CONFIG_ERROR]` (also `CONFIG_UNKNOWN_KEY`, `CONFIG_UNKNOWN_GATE`) and `transient` when all engines are paused.
- andon: auto-answer widen_repair_candidates from repair facts
- andon: start andon.on_raise command when an andon is raised
- tick: add tick --all pass over every configured line
- config: reject unknown keys, bad shapes and out-of-range timeouts
- mcp: add read-only tools for deps, tier, comments, doctor and rehearse
- develop: let implement ask to widen allow_paths when it makes no commit
- **Breaking:** env: remove ISSUESMITH_TIMEOUT_SEC and automatic .env loading
- cli: add payload functions behind the command branches
- mcp: add sixteen tools and rewrite OPERATIONS into leaf rows
- develop: redo verify and review through check_of with the in-step loop's bookkeeping
- design: stop the design step when the Issue premise does not hold
- andon: drop the default resume for repair_limit review_failed
- skills: bundle skills in the package and name MCP tools
- andon: classify task.failed, oscillation and base-branch repair failures
- errors: raise InvalidValueError with hints for StepResult and issue metadata parse errors
- deps: declare lower bounds for runtime dependencies and test them in CI
- **Breaking:** config: reject old rule ids instead of translating them
- cli: require --by for andon answer unless stdin is a terminal outside a DAG job
- queue: start the then phase through the queue instead of ghdag trigger
- andon: list open andons without an Issue in andon list and queue status
- **Breaking:** config: remove the no-op version section from issuesmith.yaml
- main-health: add --rerun and reject unknown arguments

### Changed

- `engine check` checks the command of every engine in a role's routes (fallbacks included), takes the command from the ghdag registry (Cursor: `cursor-agent`, not `agent`; the model listing probe runs `cursor-agent --list-models`), and compares heavy-route models and the state model with the allowlist. A setup that passed before can now report missing fallback commands or heavy models outside the allowlist.
- An unknown argument to `main-health` now fails with `UNKNOWN_ARGUMENT` (exit code 2) instead of being ignored.
- A step start keeps the label of an andon that has no answer yet, so a restarted step no longer hides it from `andon list`, `andon answer` and `andon diagnose`. A failed `widen:<files>` answer now exits with `error[FAILED]` and a hint instead of printing `answered`. A closed Issue leaves `in_flight` unless a step process is running, and `queue doctor` reports it as stale. An `andon answer` that exited 1 without output could not be traced from the code and is not changed.
- `QueueStore.lock()` and `dispatch_lock()` raise `ConfigError` (`CONFIG_ERROR`) when a queue path from the config resolves inside the installed package, instead of writing queue files there. Paths passed explicitly are not checked. The test suite no longer writes queue files into the source tree.
- The `then` phase is no longer started by the runner hook with `ghdag trigger`. The hook adds a `queue-chain` request, and the next phase starts on the next queue tick, only when the queue runs, and waits for `allow_paths` conflicts like any other request.
- `github_api_status` emits `GitHubApiLowEvent` on every call while the allowance is low; `GitHubApiRecoveredEvent` is still emitted once.
- An invalid `StepResult` combination and a missing or malformed leading yaml metadata block in an Issue body (`parse_issue_metadata`) now raise `InvalidValueError` with the code `INVALID_VALUE` and a hint that names the next step. The messages are unchanged and the errors are still `ValueError`. A host step that returns an invalid `StepResult` now exits with code 2 instead of an uncaught traceback.
- The runtime dependencies now have lower bounds: `pyyaml>=6.0.3`, `ruamel.yaml>=0.17.22` and `packaging>=20.0`. CI tests them at exactly these versions in the `lowest-deps` job.
- `TESTING.md` T12 now states that there is no coverage floor and that CI only reports coverage.
- A `repair_limit` andon with cause `review_failed` no longer has a default resume. `andon answer` lists its resumes with `source: repeated`, and `fix_kinds` recommends `edit_issue` first.
- The three skills (`file-issue`, `operate-line`, `report-line`) moved into the package and ship at `issuesmith/skills/<name>/SKILL.md` (source checkout: `src/issuesmith/skills/<name>/SKILL.md`). They now name the MCP tool next to each command, no longer list `--phase` or `engine switch` choices that drifted from the CLI, and the MCP instructions name all three. A convention test checks the tool and command names in the skills.

### Fixed

- `dispatch` checks `issue_number` once before any step code runs: a missing value fails with `MISSING_ARGUMENT`, a non-integer or non-positive one with `INVALID_VALUE`, both with a hint. `engine run`, `run-guarded` and `run-verified` report a missing or non-UTF-8 template as `NOT_FOUND` / an L1 error with a hint instead of `REJECTED:`, and `run-guarded` reads the template before any `--requires-step` gate. `gh` keeps ghdag's stderr and adds a `hint:` line for a not-found error.
- `main-health` no longer records pytest captured ERROR log lines (`ERROR    logger:file.py:10 ...`) as failing tests; only `FAILED` / `ERROR` summary entries count.
- `engine check` no longer reports the `repair` step as missing from the workflow; the repair step is started by dispatch, not by the workflow.
- `engine check` no longer ends with `KeyError` for an engine registered through `engine_modules`; an unregistered engine is an error line.
- `lanes check --json`, `milestone status --json` and `rehearse check-steps --json` print failures as a JSON error object on stdout, as the output contract says. `rehearse check-steps --json` reports the original code and hint of a config error (for example `NOT_FOUND` for a missing `--config` file). Plain-text output and exit codes do not change.
- Engine commands now fail with `ConfigError` (`NOT_FOUND`) when `ISSUESMITH_CONFIG` names a missing file or no config exists, instead of silently using every configured engine role. The engine no longer has its own config search; it uses `current_config_path()`, so the test isolation of the package fallback covers it too.
- The merge step now removes the worktree and the local branch of the Issue when `paths.worktrees_dir` is not the default `.claude/worktrees` (the bundled develop line uses `.worktrees`). The cleanup selects worktrees below the configured directory and runs from the main checkout, so it no longer removes the directory it runs in and no longer ends in a `merge.close_issue_failed` andon after a successful merge. `CLEANUP: skip branch ...` is printed when a branch cannot be deleted.
- `closing_pr_exists` now reports `could not read PR list: ...` with the exception type and message, and logs a warning, when both the raw PR list and `pr_list` fail, instead of reporting that no closing PR exists.
- `observe` no longer raises a `dag_terminated` andon for a task that ended because of an answer. When an andon of the Issue was answered with `reject`, `resume`, `resume_from_<step>`, `widen:<files>`, `redesign` or `design_changed` during the task (or up to five minutes after it failed), the failure is marked as seen and raises no andon, on later ticks and in the reduced low-API mode as well. A task that started after the answer still raises. Answers posted by `observe` itself do not count.
- The `repair.gave_up` andon no longer offers untracked or git-ignored files (such as a generated `.coverage`) in `facts.repair_widen_candidates` or in the `widen:` option. The `widen:` option of the andons raised by the requires loop and the oscillation check leaves them out too.

### Removed

- `QueueStore.set_halt` and `QueueStore.clear_halt`. Use `QueueStore.add_block` and `QueueStore.remove_blocks` instead.
- `issuesmith.body_editor.apply_milestone_normalizers`. Use `relocate_sub_plan(normalize_sub_headers(body))` instead.
- `issuesmith.observe.main_health.load_log_tail`. It has no replacement.
- `DispatchBlockedEvent`, `ForgeUnavailableEvent` and `VersionSkewEvent` from `issuesmith.observe.events`, and their branches in `issuesmith.observe.policy.evaluate`. No code created these events. An `ObserveEvent` of kind `dispatch_blocked`, `forge_unavailable` or `version_skew` now gives a `WaitAction` with `unknown event: <kind>`.

### Breaking

- `issuesmith andon answer` without `--by` used to record the answer as `human`. Now it records `human` only when stdin is a terminal and `GHDAG_TASK_UUID` is not set; otherwise it exits with `error[MISSING_ARGUMENT]` without answering and the andon stays open. Pass `--by agent` or `--by human` in scripts and jobs.
- `ISSUESMITH_TIMEOUT_SEC` is no longer read. It used to override the LLM run timeout of every role that had no `timeout_sec` in the engine state; `load_config` now raises `ConfigError` when it is set. Set `engines.<role>.timeout_sec` in `issuesmith.yaml` instead.
- Importing `issuesmith.context_hook` no longer loads a `.env` file into the process environment, and `python-dotenv` is no longer a dependency. Before, the first `.env` found above the installed module was loaded. Export `GITHUB_TOKEN` and other variables in the environment of the process that starts the runner and the watcher.

- The extracted develop line (`config extract-line develop`) handles gate violations of `verify` and `review` with a ghdag redo instead of repairing inside the step. `verify` and `review` have `check_of: implement`, `review` no longer has `recheck`, and the workflow has `redo: {from: implement, max: 8}` on both steps. Lines extracted before keep working unchanged. After extracting again, each attempt is a separate ghdag task and the upper limit is also set by `redo.max` (a used-up `redo.max` raises the `repair_limit` andon). To move an existing line by hand: add `check_of: implement` to `verify` and `review`, remove `recheck` from `review`, and add `redo: {from: implement, max: 8}` to both steps in the workflow.

### Added

- The design step of the develop line can stop with the reply code `DESIGN_NOT_NEEDED` when the target of the Issue is no longer used. This raises the `design.not_needed` andon with the answers `reject`, `premise_confirmed` and `resume_from_design`; agents never answer it. Lines extracted before keep their own prompt and never return the code until extracted again.
- Sixteen MCP tools: `issuesmith_queue_doctor`, `issuesmith_engine_show`, `issuesmith_engine_check`, `issuesmith_milestone_status`, `issuesmith_config_show` and `issuesmith_config_schema` (read-only), and `issuesmith_queue_audit`, `issuesmith_queue_enqueue`, `issuesmith_queue_dequeue`, `issuesmith_queue_release`, `issuesmith_queue_unblock`, `issuesmith_andon_answer`, `issuesmith_andon_diagnose`, `issuesmith_labels_reconcile`, `issuesmith_resume` and `issuesmith_milestone_resume` (change state). Limits that apply to the tools only: `queue enqueue` is always `automation` and takes no `force`; `queue dequeue` needs a non-empty `reason`; `queue unblock` needs `kind` or `scope`; `andon answer` is recorded as `agent` via `mcp` and accepts only an action with `agent_may_answer`; `resume` takes exactly one of `from_step` / `phase` and no `force` or `rebuild`. The CLI is unchanged.
- MCP tools reject an argument that is not in their schema with JSON-RPC error `-32602` (`Invalid params: unknown argument <name>`), and keep anything a tool or its child processes print off stdout.
- `implement` can ask to widen `allow_paths`: when it makes no commit and its reply has `widen: <path>` lines for files outside the allowed paths, the `implement.no_commit` andon is a `decision` with a `widen:<files>` option and `facts.repair_widen_candidates` / `facts.widen_allowed_paths`. The `widen_repair_candidates` auto-answer action accepts such an andon only for test files or files in the same package as an allowed path (`outside_package`, `missing: widen_allowed_paths`). The parser moved to `issuesmith.lines.develop._shared`.
- MCP tools `issuesmith_deps_check`, `issuesmith_tier`, `issuesmith_comments`, `issuesmith_doctor` and `issuesmith_rehearse_check_steps`, returning the same JSON as the matching CLI commands. Tools can now declare optional arguments.
- `issuesmith tier <step> --json` prints `{"step_id": ..., "tier": ...}`.
- `issuesmith tick --all`: one pass of `queue tick`, `observe --apply`, `andon auto-answer --apply`, `lanes check --apply` (when `paths.lanes` is set) and `main-health` over the current config and every `line_configs` line, each step in a child process with `ISSUESMITH_CONFIG` set. A failed step or unloadable line config does not stop the pass; the exit code is `1` if any failed.
- `andon.on_raise`: an optional command (argument vector, no shell) started once, detached, after an andon is posted, labeled and recorded. It receives `ISSUESMITH_ANDON_ID` and `ISSUESMITH_ANDON_ISSUE`. A command that cannot be started logs a warning and writes an `andon_on_raise_failed` metrics row.
- `andon.auto_answer` rule action `widen_repair_candidates` answers a `repair.gave_up` andon with `widen:<files>` built from `facts.repair_widen_candidates`, and refuses the whole list (escalation `auto_answer_refused`) for an empty list, more than `max_files` (new rule key, default `5`) entries, or absolute, `..`, comma, directory, wildcard or `.md` entries. The repair step now writes the list from `widen: <path>` lines in its failed reply. A `widen:` answer on a repair andon resumes the failed step instead of `repair`.

### Fixed

- A run that reaches `prepare` with an open dependency no longer goes on to `implement` when the queue did not admit it. `dispatch prepare` parks the Issue in `waiting_deps` with a resume payload from `prepare`, posts a `prepare.parked_for_deps` comment and exits `1`; `on_task_failure` posts no failure comment and raises no andon for such a parked run. `resume` parks instead of starting the phase when it cannot read the Issue. `phase_deps_blocked` and the queue's waiting-deps check treat every `deps_terminal` failure (also dependency references that are not declared) as blocked, and the milestone chain reads the child body from the forge when the listed body is empty.
- A child Issue created by the split step now carries the parent sections its `#### Sub N` block names as `Parent issue § "<heading>"`. The text is copied into the child's design section between `issuesmith:parent-section` markers, survives the polish step unchanged, and a heading that is missing, ambiguous or contains sub blocks makes the split plan invalid (`split.plan_invalid`).
- The `widen_repair_candidates` restriction (test files or same package only, `facts.widen_allowed_paths` required) now applies to every `implement.no_commit` andon, not only to andons whose step is named `implement`.
- `resume` and `recovery.plan` now use the configured workflow name and the directory of `paths.exec_jsonl` for exec records and frozen orders, instead of `issuesmith` and `<root>/jobs`.

### Changed

- `run_check` (the evaluation of a `check_of` step) records the same metrics and side effects as the in-step repair loop (`requires_check` and `requires_repair` metrics, flaky tests, preexisting failures and violations, review reverts, derived allow paths), passes the previous review findings to the review gate on a redo, and applies the same oscillation check against all earlier attempts and the same safety limit (`repair.max` plus the initial blocking violations). The redo section has the new keys `repairs`, `initial_blocking`, `history` and `previous_findings`. `record_findings=False` turns the new records off.
- `issuesmith rehearse check-steps` rehearses a `check_of` step that requires `review` whether or not it accepts `ac_complete`; a check-only step with `accepts` is still reported as unsupported.
- `OPERATIONS` has one row per leaf command (equal to `issuesmith.cli.leaf_commands()`); every row has an MCP tool or a reason, and the placeholder reasons are gone. `OPERATIONS` rows have a new `mcp_changes_state` field; `readOnlyHint` is false for the tools that change state, and every tool description starts with `Read-only: ` or `Changes state: `. `issuesmith mcp` is no longer described as read-only, and the README section is now `### MCP tools`.
- The README Public API table now lists only the names meant for callers (107 to 39); names in a module's `__all__` that the table does not list are internal. `__all__` itself is unchanged.
- Queue reads and `preexisting_failures.read_records` report unreadable lines as one logged warning instead of stderr lines, and `read_github_api_state` reads through `ghdag.io.read_latest_rate_limit`.
- `issuesmith.andon.__all__` now also lists `AndonSink`, `ResumeBlockedError`, `answer`, `answer_if_open`, `apply_auto_answers`, `diagnosis_signature`, `from_comment`, `iter_open_andon_issues`, `list_open`, `list_open_records`, `note`, `plan_auto_answers`, `raise_step_andon`, `redesign_options` and `write_closed_andons`; `issuesmith.queue.__all__` also lists `QueuePlan`, `apply_redispatch_labels`, `handler_for_failed_step`, `infer_redispatch_phase`, `issue_target_meta`, `main`, `open_pr_issue_refs`, `phase_deps_blocked`, `phase_preconditions`, `phase_role_map`, `plan`, `required_engines`, `resolve_engine`, `status_payload`, `step_before` and `sync_waiting_deps`. `metrics_events`, `worktree`, `diagnose`, `mcp` and `target_checks` list `metrics_sink`, `parent_uuid`, `utc_ts`, `fetch_base_gate_result`, `diagnoses_ledger_path`, `serve` and `parse_target_checks`. Renamed without an alias: `worktree._branch_on_remote` to `branch_on_remote`, `pr_scope._strip_path` to `strip_path`, `gate_rules.common._paths_from_metadata` / `_parse_allow_paths` to `paths_from_metadata` / `parse_allow_paths`, `milestone._list_scope_milestone_parents` to `list_scope_milestone_parents`, `resume._downstream_steps` / `_format_blockers_message` to `downstream_steps` / `format_blockers_message`. `issuesmith.verbs` no longer re-exports `determine_tier`; import it from `issuesmith.step_tier`.
- `issuesmith.config.__all__` now lists `ConfigError`, the config section types, `current_config_path` and the new `isolated_config_cache`. `verbs.merge.merge_pr` takes the configured `merge_method` when `method` is omitted. `rehearse check-steps --config PATH` now picks the steps to rehearse from `PATH`, and restores the config cache afterwards.
- `issuesmith.contract.__all__` now also lists `ANDON_KINDS`, `ANDON_PREFIX`, `LabelWriteForbidden`, `PHASE_STATUSES`, `QUEUED`, `StepVerdict`, `WAITING`, `change_paths_for_repo`, `extract_change_table_rows`, `first_section`, `iter_sub_blocks`, `normalize_path`, `parse_frontmatter_fields`, `parse_table_rows`, `plan_dep_refs`, `sub_block`, `sub_header_re`, `table_cell_spans`, `validate_frontmatter`, `check_andon_kind`, `has_bare_plan_dep_ref` and `replace_plan_dep_refs`, and `issuesmith.gates.__all__` also lists `BASE_CATCH_UP_RULE_IDS`, `ENVIRONMENT_RULE_IDS`, `Verdict`, `is_non_repairable_rule_id`, `resolve_gate` and `validate_step_requires`. `issuesmith.contract._check_andon_kind` is renamed `check_andon_kind`.
- The lanes ledger now raises `ConfigError` (naming the key path, with the received value in the hint) for a non-mapping `workflows`, a non-string workflow name, a non-list `workflows.<name>`, a non-integer item in a workflow list (previously skipped) and a non-list `high_labels` (previously split into characters). The old-state-file hint now shows `issuesmith engine switch <role> <engine> [--model M]`, which the parser accepts.
- Config validation is stricter: unknown keys in `observe.main_health`, each `observe.workflows` item, `andon.diagnose` and each `andon.auto_answer` rule now raise `CONFIG_UNKNOWN_KEY`; `supported_repos` must be a list and `concurrency.per_engine` a mapping; `engines.<role>.timeout_sec` must be a finite number >= 0. Each used to be accepted or end in a bare `TypeError`.
- A broken queue state file (unreadable, not UTF-8, not JSON, or not a JSON object) now fails queue commands with `CONFIG_ERROR` (`QueueStateBrokenError`) instead of being read as empty and overwritten.
- `issuesmith comments` now reports `INVALID_VALUE` (with a hint, no traceback) for non-UTF-8 stdin, a `comments` value that is neither missing, `null` nor a list, and any item that is not an object with a string `body`. Falsy non-list values such as `""`, `0` and `false` are no longer treated as empty.
- Fetching Issue comments now logs a warning when `get_issue_comments` fails and another when the `issue_get` fallback fails too, instead of failing silently.
- The gate rules now share their metadata path readers (`_paths_from_metadata`, `_parse_allow_paths`) through `issuesmith.gate_rules.common` instead of keeping private copies in each rule module. No change in behavior.
- `verbs.children` now uses the child-listing and metadata helpers from `issuesmith.milestone` instead of keeping private copies. No change in behavior.
- `resume`, `ops.version_bump`, `lines.develop.pin`, `lines.develop.merge` and `lines.develop.publish` now share `issuesmith.gitcmd.run_git` instead of each defining its own copy. Behavior is unchanged.
- Removed unused `worktree.prepare_local_worktree`, `worktree.require_yaml_metadata`, `worktree.handle_milestone`, `worktree.prepare_cross_repo_worktree` and `worktree.CALLER_STEP_ENV_VAR`. None had a caller.
- Removed unused functions `ops.preflight.check_post_merge`, `ops.preflight._check_post_merge_stable_install`, `ops.preflight._check_post_merge_tag`, `ops.preflight._check_post_merge_restart`, `ops.preflight._repo_to_pkg_name`, `ac_contract.contract_failures`, `ac_contract.pending_manual_checks` and `rule_ids.rule_id_matches`. None had a caller.
- Removed unused functions `gates.worktree.line_has_cjk`, `quota_gate.read_github_api_notified`, `gate_rules.milestone_subdesign_rules.infer_sub_dependencies`, `gate_rules.scope_coupling.deletion_search_keys`, `gate_rules.scope_coupling.check_deletion_references` and `branch_reuse.record_base`. None had a caller.
- Bare `issuesmith deps` now exits 2 with `error[MISSING_ARGUMENT]: subcommand required` instead of printing help and exiting 0. Callers that ran bare `deps` to get the help should use `deps --help`.
- Malformed `targets` in an issue body (metadata or acceptance criteria) now raise `InvalidValueError` (code `INVALID_VALUE`, with a hint showing the expected form) instead of a plain `ValueError`. It is still a `ValueError`.

### Removed

- `issuesmith.pr_scope.DEFAULT_FORBIDDEN_PR_PATHS` (use `get_config().forbidden_pr_paths`).
- `issuesmith.contract.SUB_HEADER_RE`. Call `sub_header_re()` instead.
- Removed the unused modules `issuesmith.ac_complete_entry` and `issuesmith.design_lint_entry`; the gate logic stays in `gate_rules/ac_complete_rules.py` and `gate_rules/design_lint_rules.py`.
- The `scope_coupling.ignore_symbols` config key. Setting it raises `ConfigError`.

### Fixed

- README "Config file resolution" no longer sends readers to the private `reset_config_cache()`; it says to call `load_config(path)` to read the file again.
- A resume from `implement` after a `check_of` review rejection now carries the findings into the implement order (a section appended in code, so custom templates get it) and returns the andon `implement.findings_unaddressed` when the branch head is unchanged instead of reporting `IMPL_DONE`. `run_check` records its findings (also on `repair_oscillation` and `repair_limit`) under `<jobs>/resume-findings/<issue>/` and clears them on pass; rehearsals pass `record_findings=False`.
- `resume` now sets the `used` count of the ghdag redo state of the re-run steps back to `0`, so the first rejection after a resume is sent back for repair instead of failing at once with the redo limit.
- The review launcher no longer fails with `Argument list too long` on a large diff: `issue_body` and `diff` now go to `issuesmith dispatch review` in a temporary JSON file named by the new `context_file=PATH` argument (read and deleted by `dispatch`) instead of the command line. A file that cannot be written raises a `review.context_file_failed` andon.
- A task that fails without being retried now raises a `broken` andon (`task.failed`) from the develop runner hook, so the issue stops showing `<phase>-running` and `andon list` and `queue status` show it, even when observe is not scheduled. No andon is raised for an `ENGINE_ERROR` that ghdag reruns or when the issue already has an andon.
- `READ_ONLY` is now part of `issuesmith.cli_errors.ERROR_EXIT` without importing `issuesmith.cli`; a convention test checks that every literal `fail()` code and every `IssuesmithError` subclass code is in the table.
- `issuesmith andon answer <unknown-id>` now prints `error[NOT_FOUND]: Andon not found: <id>` with a hint and exits 1 instead of a traceback. `answer()` and `note()` raise `AndonNotFoundError` (an `IssuesmithError` and still a `KeyError`), and `ResumeBlockedError` is now an `IssuesmithError` (code `FAILED`) and still a `ValueError`.
- `verify` input errors (missing body or labels file, conflicting `--body-file` options, missing issue number), `queue dequeue` for an unknown request and `queue enqueue` validation errors now print a `hint:` line on stderr. Codes, messages and exit codes are unchanged.
- `--help` / `-h` now prints usage for `comments`, `context`, `dispatch`, `gh`, `main-health`, `mcp`, `metrics`, `tier` and `verify` instead of running the command or failing.
- `resume` failures (rebuild, changed design, no steps to reset, upstream blockers, missing `ghdag dag recover`) now print `error[CODE]:` and `hint:` on stderr instead of bare text.
- Importing `issuesmith.ops.labels` (and `issuesmith.verbs.children` / `issuesmith.lines.develop.split`) no longer reads the config; it no longer fails with `ConfigError` when the config has no `phases`.
- The repair step now rebases onto `origin/<base>` before calling the LLM, so it no longer loops on errors already fixed on the base. With `repair.push: true` it pushes with a lease on the remote commit seen before the rebase instead of a plain push.
- A change-table path cell with text after the closing backtick (for example "`src/x.py` line 10") now yields the path inside the code span instead of a value with a stray backtick, so it no longer fails `change_table_scope`. The `fix_hint` now says to write only the path in the path cell.
- The bundled develop line now sets `metrics.done_step: merge`, so `metrics leadtime` and `metrics rework` run on a freshly extracted line.
- `metrics rework` and `metrics leadtime` runtime errors now use `error[CODE]:` / `hint:` on stderr, or one `{"error": ...}` object on stdout with `--json`. Invalid `--since` now exits 2 instead of 1.
- `queue doctor` no longer prints `doctor ok` after `error[FAILED]` when the forge client cannot be built or the untracked check fails; the error now carries a hint and the exit code stays 1.
- `issuesmith.cli.main` now reports an upstream `GhdagError` (for example a missing `GITHUB_TOKEN`) as `error[<CODE>]:` with exit 1 instead of a traceback; `fail()` exits 1 for a code not in `ERROR_EXIT`.

## 0.247.0 - 2026-12-25

### Breaking

- The MCP server is now served by `ghdag.mcp.McpServer`. A tool handler that raises an exception other than `IssuesmithError` now returns an `isError: true` result whose text is `{"error": {"code": "TOOL_FAILED", "message": "<Type>: <exc>", "hint": null}}` instead of a JSON-RPC `-32603` error. Migration: read the failure from the tool result instead of the JSON-RPC error.
- `issuesmith.andon.Andon` (the deprecated alias of `AndonRecord`) is removed. Migration: replace `from issuesmith.andon import Andon` with `from issuesmith.andon import AndonRecord`; `issuesmith.contract.Andon` is unchanged.
- `ISSUESMITH_ENGINE_WAIT_POLL_SEC`, `ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC`, `ISSUESMITH_ENGINE_WAIT_MAX_SEC`, `ISSUESMITH_FETCH_LOCK_WAIT`, `ISSUESMITH_FETCH_TIMEOUT_SEC` and `ISSUESMITH_PYTEST_TIMEOUT_SEC` are no longer read; setting any of them to a non-empty value makes configuration loading raise `ConfigError`. The defaults now in force are: poll 60 s, max wait 21600 s, fetch lock wait 30 s, fetch timeout 300 s, command timeout 1500 s. Migration: unset the variables in process definitions, shell profiles and task environment files; there is no replacement key.
- The lanes ledger (`paths.lanes`) now rejects unknown top-level keys with `ConfigError` (`lanes check` exits with `error[CONFIG_ERROR]`). Migration: remove the keys named in the error from the ledger file, or move them to a file owned by the consumer.
- The lanes ledger now rejects values that used to load by accident, with `ConfigError` naming the key path (`lanes check` exits with `error[CONFIG_ERROR]`): floats (`3.0`), `"+5"`, booleans, non-numeric items, a non-mapping `lanes`, a non-list lane value (it was dropped silently), and a scalar `hold`, `backlog` or `high` (`hold: "12"` loaded as `{1, 2}`). Broken YAML also raises `ConfigError`. Migration: write plain integers or decimal strings, and use YAML lists for `hold`, `backlog`, `high` and each lane.
- `queue status --json` and the MCP tool `issuesmith_queue_status` no longer emit `halt` and `halt_reason`. Migration: `halt` is `len(blocks) > 0`; `halt_reason` is the `reason` of the block with `scope == "all"` if there is one, otherwise of the first block.
- Task failure comments without a ```` ```issuesmith-task-failure ```` block (the bullet-line form) are no longer read. No action is needed for old comments: they are only read for the task that wrote them.
- A leading `--- ... ---` metadata block is no longer read. Migration: rewrite it as a fenced ```` ```yaml ```` block at the top of the body.
- Change tables without the repository, path and type columns of the language pack (the headerless `| path | type | description |` form) contribute no paths. Migration: give the table the `change_table_columns` header.
- `tier <step_id>` for `pr_diff` steps no longer accepts `--p2-all-pass`; `--gates-pass` is required. Migration: replace `--p2-all-pass X` with `--gates-pass X`.
- `queue reset` is removed. It changed nothing, so nothing replaces it: use `queue unblock` to remove blocks or `labels reset <issue>` to reset an Issue's phase labels.
- `issuesmith.queue_triage` is renamed to `issuesmith.queue_decision`, and the language-pack message keys `queue_triage.*` are renamed to `queue_decision.*` (message text unchanged). Migration: change the import path to `issuesmith.queue_decision`; in custom language packs rename every `queue_triage.<id>` key under `messages` to `queue_decision.<id>`. A pack that still uses the old keys raises `ConfigError` naming the new prefix.
- `<config root>/.issuesmith-engine` and the one-word `sonnet` / `applied` state file are no longer read. If `.issuesmith-engine` exists, `engine show`, `engine switch` and dispatch raise `ConfigError`. Migration: note the roles set in the old file, delete `.issuesmith-engine`, then run `issuesmith engine switch <role> <engine> [<model>]` for each role (this writes `paths.engine_state`).
- The queue state file's `halt`, `halt_reason`, `halt_scope`, `halt_event` keys are no longer converted on read; a file that has any of them makes queue commands fail with `CONFIG_ERROR` (`queue state file <path> has legacy keys: ...`). Migration: run `issuesmith queue migrate` (add `--dry-run` first to see the change).
- `issuesmith queue` no longer accepts `--queue-path`, `--state-path` or `--lock-path`; they fail with `UNKNOWN_ARGUMENT`. Migration: remove the options from `queue` calls and set `paths.queue`, `paths.queue_state` and `paths.queue_lock` in `issuesmith.yaml`; to work on another queue, point `ISSUESMITH_CONFIG` at another config file.

### Added

- `issuesmith.andon.AndonRecord`, the full posted andon record.

### Changed

- Atomic writes, locks, and JSONL reads now go through `ghdag.io`. The JSONL skip warning now comes from logger `ghdag.io.atomic` with the text `skipped N broken line(s) in <path>`, and lines that parse to something other than a JSON object are counted in it.
- Every remaining environment variable read and scoped write goes through `issuesmith.env` (new `scoped`, `repair_active` and `redo_*` accessors); the three `GHDAG_REDO_*` variables are now listed in the README; behaviour is unchanged.
- Reply blocks are read only through `ghdag.dag.split_reply_block`; for an invalid reply block, the text used for failure tails no longer keeps the two fence lines.
- Environment variable reads in `config`, `engine`, `cli`, `worktree` and `metrics_events` go through the new `issuesmith.env` module; behaviour is unchanged.
- `issuesmith.andon.Andon` is now a deprecated alias of `AndonRecord` that a later release removes. Constructing `issuesmith.contract.Andon` or `AndonRecord` with a `kind` outside `ANDON_KINDS` now raises `InvalidValueError`. An andon comment with an unknown `kind` is skipped with a WARNING.
- A `repair_limit` andon now recommends resuming from the nearest upstream step that writes code (`implement` for `review` and `verify`) instead of the failed step, which re-checked unchanged code. `resume_from_<failed step>` is still listed.
- Milestone chains now close the parent once every child is terminal: as `completed` if any child merged, and as `not_planned` if none merged. A child closed as not planned no longer halts the chain.
- Exec.jsonl idempotency keys with five parts, or with a non-decimal generation or issue, are no longer read as keys by observe, DAG state, diagnosis, or the develop hooks. An empty handler still yields its issue number in observe.
- ghdag helpers are imported from package-level public names (`ghdag.io`, `ghdag.config`, `ghdag.status`), and the minimum ghdag version is now 0.167.0.

### Added

- `queue status` shows each active request's recorded wait reason (`wait=<label>`), with the minutes left while waiting for the line to settle, and `queue status --json` adds `wait_reasons`.
- `queue status` reports `halted_chains`, and `queue doctor` reports `halted_chain_parents` and exits non-zero when a chain is halted.

### Fixed

- Queue redispatch and `andon diagnose --apply` now pass `--workflows-dir` and run `ghdag trigger` from the config root, as andon redesign and phase `then` already did.
- A reply block with `status: wait_slot` now reads as `WAIT_SLOT` instead of `REPLY_FAILED`; the status mapping now comes from `ghdag.dag.pipeline_status_from_reply_block`.
- Step metrics now find the exec row for any configured workflow name, not only `issuesmith`.
- Milestone chain children whose dependencies section lists open issues are no longer enqueued for implementation until those issues close.
- Importing `issuesmith.queue_store`, `issuesmith.lanes`, `issuesmith.queue`, `issuesmith.engine` and `issuesmith.ops.dispatch` no longer loads config. A config load error now names the file it read.

## 0.246.0 - 2026-12-24

### Breaking

- `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH`, and `AGENT_SKILLS_DIR` are no longer read; setting any of them raises `ConfigError`. Migration: move queue paths to `paths.queue`, `paths.queue_state`, and `paths.queue_lock`, metrics to `paths.metrics`, and the skills directory to `paths.agent_skills`.
- `load_config` now refuses inconsistent milestone split settings: `milestone_label` without a split phase; `milestone_label` and a split phase with `milestone_chain.enabled: false` and `mode: auto` (the former default); `milestone_chain.enabled: true` without `milestone_label`; or `enabled: true` with `mode: manual`. Migration: set `milestone_chain.enabled: true` to let the chain start the split and children automatically, set `milestone_chain.mode: manual` (with `enabled: false`) to keep starting them by hand, or remove `milestone_label` when splitting is unused.
- Compat re-exports were removed from `issuesmith.queue_triage` and `issuesmith.gate_rules.milestone_subdesign_rules`, and `ac_contract.REPO_ROOT` was removed. Migration: import `parse_frontmatter_fields`, `validate_frontmatter`, and the milestone gate helpers (`SUB_HEADER_RE`, `change_paths_for_repo`, `extract_change_table_rows`, `first_section`, `iter_sub_blocks`, `normalize_path`, `parse_table_rows`, `plan_dep_refs`, `table_cell_spans`) from `issuesmith.contract`, not from those modules; use `get_config().root` or pass `repo_root` to `contract_failures` instead of `ac_contract.REPO_ROOT`.
- The bundled develop line now ships with `milestone_chain.enabled: true`, so split and child develop runs start automatically. Migration: to keep manual starts, remove `enabled: true` and set `milestone_chain.mode: manual`.

### Added

- New `issuesmith resume <issue> --rebuild` (`issuesmith.resume.rebuild_from_p0`) deletes the issue's branch on `origin` when it exists, removes the worktree and the local branch, and resumes from the prepare step with `--force`; nothing changes when the remote branch cannot be read. The refusal line for a changed design now names this command, and andons on an Issue whose recorded design no longer matches offer only the new `design_changed` action (never answered by agents), which runs the rebuild.
- `prepare` records a fingerprint of the Design and Acceptance Criteria sections when it creates a worktree (`issuesmith-design.json` in the worktree's git directory), and `resume` from `prepare` or a later step of its phase returns 1 with one stderr line naming the worktree and the `prepare` step when the Design or Acceptance Criteria changed since then or the record is malformed. When the record cannot be written, `prepare` removes the new worktree (and the branch, when it created it) and raises a `broken` andon `prepare.design_snapshot_failed`. New `issuesmith.design_snapshot` module and `issuesmith.resume.design_state`.
- New `issuesmith preexisting-failures list [--json]` command prints the base-branch failure records; `--json` matches the `issuesmith_preexisting_failures` MCP tool, which is now listed in `README.md` and `llms.txt`.
- New `milestone_chain.mode` (`auto` or `manual`, default `auto`).
- New config path `paths.agent_skills` (`~/.agents/skills` by default) for the skills directory checked by `doctor`.
- Opt-in `andon.agent_answer.after_issue_edit` (default `false`, requires a forge with GraphQL) allows one agent `resume_from_<step>` answer on `issue_design` andons when the Issue body was edited after the andon was raised.
- New `issuesmith.operations` module (`OPERATIONS` table) centralizes CLI command and MCP tool metadata; MCP tool names now come from that table.
- Added `SECURITY.md` with a link from `README.md`.

### Changed

- `issuesmith dispatch` re-reads `allow_paths` from the current Issue body YAML at the start of every step, so widening scope in the Issue (or via `widen:<files>`) applies on the next resume without rebuilding the frozen shell order; `target_repo` and `base_branch` stay frozen from the first dispatch.
- Andon widen, lane views, milestone chain ticks, observer issue reads, and precondition PR lookups log a WARNING with the issue or PR number and the exception when a forge read, comment post, or resume fails, instead of skipping silently.
- Queue and dispatch log a WARNING (or DEBUG for best-effort metrics) with the issue number and the exception when `issue_get`, a comment post, gate lookup, or metrics write fails, instead of skipping silently.
- Fallback exception handlers now log instead of failing silently: WARNING in `gates.command._baseline_ref`, `gates.worktree._baseline_ref`, `ops.labels.reconcile` (open-issue listing per andon label), `ops.publish._ensure_rebased` (conflicting commits), `ops.redo_check.run_check` (issue `allow_paths` metadata), and `repair.apply_auto_fixes` (gate `fix`); DEBUG in `scope_gate.record_p0_trip_metric`.
- The GitHub API rate-limit brake (`api_brake`) never engaged before, because `read_github_api_state` matched the key `event` while ghdag writes `event_type`. It now reads the newest record; when the remaining budget is below `min_remaining`, the queue does not start new work until the reset time.
- JSONL readers across resume, recovery, queue, diagnose, quota gate, metrics, convert-to-milestone, and the observer now log one WARNING per file read (path and skipped-line count) when a line fails to parse, using `issuesmith.observe.jsonl.parse_jsonl_lines` or the same message shape in the quota-gate reverse audit scan, instead of skipping those lines silently.
- The develop line written by `config extract-line develop` now routes design and review to `claude` / `claude-opus-5-5` and implementation to `cursor` / `composer-2.5` (was `cursor` / `auto` for all three). `composer-2.5` needs a ghdag release whose `cursor` model list contains it (ghdag 0.165.2 does not).
- Renamed `ApiBreakConfig` to `ApiBrakeConfig` (old name kept as an alias).
- A non-numeric `engines.<role>.timeout_sec` (including a boolean, which used to load as `1.0`) now raises `ConfigError` naming the key path instead of a plain `ValueError` or `TypeError`.
- `load_config` now raises `ConfigError` for a known optional section that is not a mapping, a non-mapping `engines.<role>` entry and an invalid `timezone`, and raises `ConfigError` with code `NOT_FOUND` when the explicit `path` or `ISSUESMITH_CONFIG` names a missing file.
- `dispatch` without arguments, `comments` with invalid, empty or non-object JSON on stdin, and `tier --body-file` with a missing or unreadable file now report `error[<CODE>]` plus a `hint:` line instead of printing the docstring or a traceback.
- `andon answer` now refuses an action that would resume from a step whose upstream step has not succeeded (non-zero exit, valid alternatives printed) and leaves the andon open; `andon list --json` `actions[]` offers `resume_from_<root failed step>` instead.
- Without `milestone_label`, the scope-size gate `fix_hint` tells authors to shrink the request and file it again instead of suggesting a milestone split.
- `ops.labels.reconcile` binds its queue store to config `paths` rather than a default `QueueStore()`.
- CLI errors and preflight docs no longer reference `CLAUDE.md`; foreign-repo issue create points at the configured repository using only in-repo paths.
- `QueueStore` no longer uses a per-test directory under pytest when `ISSUESMITH_QUEUE_DIR` was set.
- CI workflows declare read-only top-level `permissions` (the release job keeps write access); the ok gate runs against the lowest supported ghdag with PR skip allowance.

### Removed

- Environment variables `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH`, and `AGENT_SKILLS_DIR`.
- Compat re-exports from `issuesmith.queue_triage` and `issuesmith.gate_rules.milestone_subdesign_rules`.
- `ac_contract.REPO_ROOT`.
- Private helper `queue._now_jst` (renamed to `_now_local`).

## 0.245.4 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
