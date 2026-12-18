# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## Unreleased

## 0.245.3 - 2026-12-18

### Fixed

- queue: abort dispatch when label projection fails
- address CP2 review findings (#10171)
- cli: import get_forge before labels subcommand branches
- dispatch: skip passed requires gates when HEAD moves after recheck
- develop: treat on-base merge_commit as done when worktree is gone
- logging: align levels with LG1–LG7 and add convention tests (#10209)
- resume: fail closed when exec.jsonl has no rows for the issue
- gates: surface baseline and junit report unavailability reasons
- merge: catch up PR branches on base before CI wait

## 0.245.2 - 2026-12-17

### Added

- merge: rerun failed CI once per head in m1

### Fixed

- repair: use names_pending for pending check timeout summary (#10152)
- address CP2 review findings (#10152)

## 0.245.1 - 2026-12-16

### Added

- engine: return wait_slot when quota deny is not engine pause (#10037)

## 0.245.0 - 2026-12-14

### Removed

- merge/publish: remove the per-PR version bump and the rebump-on-conflict loop (#9042).
  The merge step and publish no longer bump `pyproject.toml`; a conflicting PR returns a
  blocked andon (`not mergeable`). `issuesmith.verbs.rebump_onto_base` / `RebumpResult`,
  `issuesmith.bump_commits` (`BumpCommitsError`) and `issuesmith.version_policy` are gone.
  Release cuts via `issuesmith version-bump` are unchanged.
- scope_coupling: remove the caller/test coupling checks (#9167). Violation ids
  `scope_coupling.tests_outside_allow_paths`, `scope_coupling.callers_outside_allow_paths`,
  `scope_coupling.code_consts_pinned_outside_allow_paths`,
  `scope_coupling.behavior_pinned_outside_allow_paths`,
  `scope_coupling.path_string_outside_allow_paths` and `scope_coupling.root_unavailable`
  are gone, along with the allow_paths auto-widen (`autofix_note` /
  `autofix_new_allow_paths`) and the `scope_mode: internal` declaration. The deletion
  referrer check (`scope_coupling.deletion_reference_uncovered`) and the
  `paths_must_not_exist` check stay and always run.
- config: the `scope_coupling` section is removed; configs that still carry it fail
  with `CONFIG_UNKNOWN_KEY`.
- language: `LanguagePack.removal_words` is removed; language packs that set it fail
  with `ConfigError`.

### Added

- scope_coupling: remove caller/test coupling and config section
- labels: store issue phase progress in queue state (#9445)
- merge: remove PR-per-version bump and rebump path
- api: align package __all__ with host usage (#9455)
- develop: move repair step into reference develop line (#9456)
- config: drive milestone label and phases from issuesmith.yaml
- config: adopt ghdag folder-style workflow paths
- develop: add split step and verb orchestration for milestone children
- contract: validate StepResult shape and route compat success through gates
- gates: reject merge commits in base_freshness check
- config: validate gate ids and andon_when at config load
- convert: read milestone labels and phases from config (#9820)
- develop: wire split phase into reference line (#9845)
- engine: open quota via ghdag task_quota in LLM steps (#9893)
- diagnose: skip blocked issues and reuse diagnosis by issue state
- **Breaking:** develop-hooks: move phase records to runner --hooks issuesmith.lines.develop.hooks via line_configs
- preexisting: record base-branch test failures (#9981)

### Changed

- readme: align ghdag lower bound with pyproject.toml
- readme: point repair step at issuesmith.lines.develop.repair
- **Breaking:** contract: remove StepResult exit_code, pipeline_status and recovery; use StepResult.done or StepResult.from_andon
- **Breaking:** engine: read order status from ghdag reply blocks only
- queue: read phase progress from issue_phases record (#9446)
- tests: split tests/test_queue.py for OSS_QUALITY §8.8 (#9916)

### Fixed

- deps: raise ghdag lower bound to 0.163.4
- repair: restore workflow conventions R4 test for scope_coupling removal (#9167)
- repair: coerce from_labels.phases to dict for mypy assignment (#9445)
- address CP2 review findings (#9167)
- address CP2 review findings (#9445)
- repair: isolate shared pytest queue dir and always record ready dispatch (#9445)
- vocab: drop workflow vocabulary from core paths (#9818)
- address CP2 review findings (#9818)
- repair: align metrics cause_targets test with dropped cp1 alias (#9818)
- repair: align publish gate tests with bump commit removal (#9042)
- address CP2 review findings (#9042)
- repair: remove stale _bump_before_publish mocks in merge redo tests (#9042)
- address CP2 review findings (#9455)
- develop: add rule_id to repair step Andon calls (#9456)
- develop: rely on run_guarded_output rc for diagnose success
- address CP2 review findings (#9803)
- gate-preflight: align --gate exit codes with --step
- dispatch: call step run once using signature bind
- tests: wire milestone_label into default pytest config
- engine: evaluate step gates from the active task without --requires-step
- address CP2 review findings (#9819)
- repair: replace sumipan/nexus refs in children verb tests (#9451)
- repair: remove undefined row_outcomes assignment in split step (#9451)
- address CP2 review findings (#9451)
- observe: read task failure details via ghdag read_result
- address CP2 review findings (#9806)
- repair: annotate builtin gate rule prefix dict for mypy (#9825)
- #9820: clear remaining workflow vocabulary and CLI errors
- repair: narrow issue label names to set[str] for mypy (#9820)
- target_checks: serialize ensure_setup with per-worktree flock
- address CP2 review findings (#9857)
- address CP2 review findings (#9820)
- address CP2 review findings (#9893)
- address CP2 review findings (#9908)
- address CP2 review findings (#9890)
- andon: clean up Issue and PR when andon is answered reject
- repair: export open_pr_issue_refs for andon reject cleanup (#9558)
- address CP2 review findings (#9918)
- repair: align cp2 review fixes for phase projection (#9446)
- address CP2 review findings (#9446)
- repair: rebase onto origin/main for base freshness (#9916)

## 0.244.10 - 2026-12-13

### Added

- develop: add design step module and recover_template config
- develop-line: add design phase wiring to reference line
- engine: split design step failures via run_verified on_failure

### Fixed

- dispatch: keep andons open during diagnosis (#9647)
- gates: route unverified out-of-scope failures to repair
- develop: add rule_id to design step andons
- quota: pause only tier route engines on WAIT_QUOTA (#9694)
- dispatch: include allow_paths in repair violation text
- engine: align failure_reason fallback with ghdag reply splitting

## 0.244.9 - 2026-12-12

### Added

- gates: detect base-broken tests and surface base_broken andon

### Fixed

- resume: use workflow YAML name and surface andon resume failures

## 0.244.8 - 2026-12-11

### Fixed

- andon: classify rule_ids that fell into the unknown cause

## 0.244.7 - 2026-12-10

### Fixed

- observe: hold dag_terminated while redispatch is in flight

## 0.244.6 - 2026-12-09

### Added

- queue: park dependency-blocked requests in waiting_deps
- cli: suggest near-miss commands on UNKNOWN_COMMAND hints

### Fixed

- repair: treat unreadable LLM reply as done when git shows a clean commit
- align malformed reply fixture wording with design
- repair: resolve E402 import order in waiting_deps tests (#9258)
- test: use fixed timestamp in parked milestone sub test
- restore parked request once it carries a resume payload
- checks: pass junit_family=xunit1 so failed cases include file attrs

## 0.244.5 - 2026-12-09

### Added

- queue: honor effective priority in plan and phase chain
- metrics: enrich andon_raised rows for weekly breakdown
- review: pass prior findings and repair diff on re-review (#9041)
- mcp: add read-only stdio MCP server for line observability
- gates: load lint and tests checks from origin base
- observe: suppress dag_terminated by stage andon during task run
- dispatch: raise andon when steps exit nonzero without reason
- observe: surface task result reason on dag_terminated andons

### Changed

- testing: add flaky-test principle, T17, and section
- conventions: eliminate cross-module private import ledger (#9164)
- readme: rewrite for v0.244.4 CLI, MCP, and gates

### Fixed

- version-bump: stop Y bump for __all__ additions only (#9066)
- errors: surface code and hint for CLI-facing failures (#9168)

## 0.244.4 - 2026-12-08

### Added

- scope_size: drop auto-promotion and validate LLM split plans

### Fixed

- observe: hold dag_terminated monitor while queue request is active
- scope_size: refuse promotion when slices exceed max_files (#9102)

## 0.244.3 - 2026-12-08

### Added

- gates: detect out-of-scope flaky tests and open removal issues

### Fixed

- repair: clear mypy unused-ignore and stabilize affected pytest (#8993)

## 0.244.2 - 2026-12-07

### Added

- engine: route LLM segment output to stderr only
- skills: add file-issue and operate-line guides for agents
- skills: add report-line skill for human-facing briefings
- queue: persist dispatch wait reasons for leadtime metrics

### Fixed

- resume: admit from_step resumes through queue engine slots
- repair: fall back when handler has no phase mapping (#8961)

## 0.244.1 - 2026-12-06

### Added

- develop: wait for PR CI checks before merging

### Fixed

- cli: align extract-line listing with unresolved dest path
- develop-line: declare empty requires on reference implement/merge steps
- packaging: ship lang YAML in wheel package-data
- add trailing newline to CI workflow (CP2 review)

## 0.244.0 - 2026-12-05

### Added

- lanes: enqueue lane heads only after queue preconditions
- py314: require Python 3.14 for install and CI

### Changed

- readme: state Python 3.14 floor and remove template_ids row

### Fixed

- contract: remove stage result path fields from StepContext
- target_checks: centralize child env and drop host VIRTUAL_ENV
- repair: treat unreadable LLM replies as repair.gave_up decision
- scope_size: decline auto-promotion for a single split slice

## 0.243.2 - 2026-12-04

### Changed

- py311: drop 3.10 shims and use Template.get_identifiers

### Fixed

- repair: remove tests/test_template_ids.py per AC (#8664)

## 0.243.1 - 2026-12-03

### Changed

- checks: declare version.policy none for issuesmith PRs

## 0.243.0 - 2026-12-03

### Added

- metrics: add leadtime command and shared rework helpers

### Fixed

- repair: rename row issue locals for mypy assignment (#8614)

## 0.242.7 - 2026-12-03

### Fixed

- develop: stabilize no-PR merge on Linux CI (#8596)

## 0.242.6 - 2026-12-02

### Fixed

- ci: gate releases on successful CI and match Python 3.11 matrix

## 0.242.5 - 2026-12-02

### Fixed

- typing: resolve mypy errors and gate lint with mypy

## 0.242.4 - 2026-12-02

### Fixed

- engine: fill missing roles in partial engine state files

## 0.242.3 - 2026-12-02

### Fixed

- queue: narrow priority_barrier to dispatchable high requests (#8507)

## 0.242.2 - 2026-12-02

### Fixed

- contract: default legacy m1 result filename fields on StepContext

## 0.242.1 - 2026-12-02

### Changed

- tests: replace consumer repo names with synthetic examples

### Fixed

- repair: add trailing newline to convention test (#8484)

## 0.242.0 - 2026-12-02

### Changed

- contract: rename step APIs and drop legacy gate CLI (#8483)

## 0.241.3 - 2026-12-02

### Added

- version_bump: detect multiline __all__ gains and losses (#8469)

## 0.241.2 - 2026-12-02

### Changed

- ghdag: use ghdag.dag public imports instead of ghdag.core

## 0.241.1 - 2026-12-02

### Added

- version_bump: decide Y from ast export surface only (#8479)

## 0.241.0 - 2026-12-02

### Changed

- cli: remove retired queue, lanes, milestone, and smoke entry points

## 0.240.1 - 2026-12-02

### Changed

- readme: align config tables with trimmed issuesmith.yaml schema

## 0.240.0 - 2026-12-02

### Fixed

- config: remove unused issuesmith.yaml keys per #8473

## 0.239.0 - 2026-12-02

### Fixed

- gates: hardcode sub2 config toggles in merge and gate rules

## 0.238.1 - 2026-12-02

### Fixed

- issuesmith: stop reading unused config keys in core modules (#8471)

## 0.238.0 - 2026-12-02

### Added

- cli: remove gen-live command (#8460)

## 0.237.0 - 2026-12-01

### Added

- gates: add SARIF baseline filtering to CommandLintGate (#8435)

## 0.236.0 - 2026-12-01

### Added

- gates: restore derived allow_paths on CommandTestsGate (#8434)

## 0.235.2 - 2026-12-01

### Fixed

- observe: keep dag_terminated visible when handler DAGs mask failure

## 0.235.1 - 2026-12-01

### Added

- cli: enforce ISSUESMITH_READ_ONLY for diagnose guarded runs

## 0.235.0 - 2026-12-01

### Added

- gates: drop host lint/tests and Python-default worktree gates (#8372)

## 0.234.0 - 2026-12-01

### Added

- design_lint: remove test-style gates from publish and design lint

## 0.233.0 - 2026-12-01

### Added

- target: honor version policy from checks.yaml declaration

## 0.232.4 - 2026-12-01

### Fixed

- gates: skip default lint/tests without declaration (#8350)

## 0.232.3 - 2026-11-29

### Added

- checks: run P1 tests only for files changed on the branch

## 0.232.2 - 2026-11-29

### Added

- engine: retry guarded orders once on malformed reply blocks

## 0.232.1 - 2026-11-29

### Changed

- checks: declare setup, lint, and test for issuesmith gates

## 0.232.0 - 2026-11-29

### Added

- target_checks: declare worktree setup in checks.yaml

### Fixed

- repair: TargetSetupError code and local setup output tail (#8281)

## 0.231.0 - 2026-11-29

### Added

- external_leak: drop YAML config and CJK gate check

### Fixed

- repair: remove CJK test modules per paths_must_not_exist (#8234)

## 0.230.3 - 2026-11-29

### Added

- cli: add gate-preflight --step for step requires

### Fixed

- repair: drop step_verify private imports in gate-preflight (#8224)

## 0.230.2 - 2026-11-29

### Added

- queue: skip phases when target repo is outside phases[].repos

## 0.230.1 - 2026-11-29

### Fixed

- worktree_python: skip python_bin_command when checks.yaml exists

## 0.230.0 - 2026-11-29

### Added

- target_checks: read .issuesmith/checks.yaml for lint and tests gates

## 0.229.2 - 2026-11-29

### Added

- external_leak: allow CJK added lines for listed external targets

## 0.229.1 - 2026-11-28

### Added

- review: require reply-block problems for review failures

### Fixed

- repair: replace CJK review gate messages with English (#8200)

## 0.229.0 - 2026-11-28

### Added

- config: add issuesmith.yaml JSON Schema and llms.txt

## 0.228.1 - 2026-11-28

### Added

- review: read CP2 findings from reply-block problems

## 0.228.0 - 2026-11-28

### Fixed

- milestone,repair: fail on unreadable split-plan rows and deterministic widen

## 0.227.0 - 2026-11-28

### Added

- queue: remove LLM triage and use deterministic ordering only

## 0.226.0 - 2026-11-28

### Added

- ac_contract: fail closed on broken acceptance YAML

## 0.225.2 - 2026-11-28

### Added

- config: reject unknown YAML keys at load time (#8142)

### Fixed

- repair: align config tests with CONFIG_UNKNOWN_KEY messages (#8142)
- repair: align resume/metrics tests with CONFIG_UNKNOWN_KEY (#8142)
- repair: avoid vocab hits and shrink vocabulary ledger (#8142)

## 0.225.1 - 2026-11-27

### Added

- cli: add --json for audit/check and triage fallback_code (#8141)

## 0.225.0 - 2026-11-27

### Added

- cli: align gate entry points with ContractParser (#8140)

## 0.224.2 - 2026-11-27

### Fixed

- errors: align module stderr with fail() and IssuesmithError (#8129)
- repair: align context_hook runtime tests with #8129 exit contract (#8129)

## 0.224.1 - 2026-11-27

### Added

- errors: align ConfigError and public exceptions with IssuesmithError

## 0.223.0 - 2026-11-27

### Added

- diagnose: add proposal step and deterministic parsing

### Fixed

- repair: whitelist diagnose step imports in develop line test (#8078)

## 0.222.0 - 2026-11-26

### Added

- andon: add deterministic diagnose planning and CLI

## 0.221.0 - 2026-11-26

### Added

- observe: carry task failure records into dag_terminated andon facts

## 0.220.0 - 2026-11-26

### Added

- andon: classify stop causes and gate agent auto-answers

## 0.219.1 - 2026-11-26

### Fixed

- gates: block repair on test environment failures (#8074)

## 0.219.0 - 2026-11-26

### Added

- observe: detect new DAG failure marks and unstarted tasks (#8073)

### Fixed

- repair: satisfy wallclock, vocabulary, and in_flight gates (#8073)
- repair: align pipeline andon comment time in failure-mark test (#8073)
- repair: avoid workflow vocab literal without growing ledger (#8073)

## 0.218.1 - 2026-11-26

### Fixed

- queue_triage: reject unsupported target_repo before LLM triage

## 0.218.0 - 2026-11-26

### Added

- develop: broaden DevelopLineHooks for multi-workflow failures

## 0.217.0 - 2026-11-26

### Added

- lanes: scope ledger by workflow namespace

## 0.216.0 - 2026-11-26

### Added

- lanes: expose check API and enriched lanes check JSON

## 0.215.1 - 2026-11-26

### Fixed

- cli: skip andon auto-answer for queue and live DAG issues

## 0.215.0 - 2026-11-26

### Added

- pins: remove requires_pins and pins_landed waiting

## 0.214.0 - 2026-11-26

### Added

- develop: add deterministic pin step and merge redo

## 0.213.0 - 2026-11-26

### Fixed

- version-bump: stop syncing README on publish bump (#8016)

## 0.212.0 - 2026-11-25

### Added

- develop: add publish step verbs and open-only PR reuse

### Fixed

- repair: expose publish verb helpers and sync README (#8011)

## 0.211.2 - 2026-11-25

### Added

- config: load concurrency limits from paths.concurrency overlay

## 0.211.1 - 2026-11-25

### Fixed

- milestone: read child deps only from the dependencies section

## 0.211.0 - 2026-11-25

### Added

- outcome: unify issue completion on state_reason (#7965)

### Fixed

- repair: document issue_outcome in README Architecture (#7965)

## 0.210.0 - 2026-11-25

### Added

- merge: write machine-readable result comment before closing issue

### Fixed

- repair: avoid exact version assert in bump merge test (#7964)

## 0.209.6 - 2026-11-25

### Fixed

- forge: pass issue close state_reason on all close paths (#7962)

## 0.209.5 - 2026-11-25

### Fixed

- queue: drop enqueue --after and request_meta after blocking
- repair: remove test_queue_after per AC paths_must_not_exist (#7963)

## 0.209.4 - 2026-11-25

### Fixed

- dep_extractor: avoid queue tick crash on rescue PR lookup

## 0.209.3 - 2026-11-24

### Fixed

- queue: prune stale phases inside dispatch_one

## 0.209.2 - 2026-11-24

### Changed

- readme: align v0.209.1 with source and add contract tests

## 0.209.1 - 2026-11-23

### Fixed

- resume: push rebased branch with lease after base catch-up

## 0.209.0 - 2026-11-23

### Added

- queue: prune queue lines for removed phases on tick

### Fixed

- repair: expect silent stale-phase skip on snapshot read (#7836)

## 0.208.1 - 2026-11-23

### Fixed

- queue_store: skip completed unknown phases without stdout noise

## 0.208.0 - 2026-11-23

### Fixed

- queue: select dispatch engine from config routes (#7837)

## 0.207.2 - 2026-11-23

### Fixed

- queue: derive redispatch workflow name from definition
- repair: replace CJK docstring on workflow_name (#7816)

## 0.207.1 - 2026-11-23

### Added

- config: resolve closing phase without hardcoded merge

## 0.207.0 - 2026-11-23

### Added

- merge: version bump before publish and merge-state retry loop

### Fixed

- repair: ledger merge-config vocabulary hit in config.py (#7797)
- repair: avoid merge yaml key vocab hit without growing ledger (#7797)

## 0.206.1 - 2026-11-23

### Fixed

- tests: stop pinning README content in tests (#7793)

## 0.206.0 - 2026-11-23

### Added

- version: add configurable publish bump policies (#7789)

### Fixed

- repair: list version_policy.py in README Architecture (#7789)

## 0.205.0 - 2026-11-23

### Added

- gates: run lint and tests from issuesmith.yaml commands

### Fixed

- repair: satisfy convention gates for command gates (#7788)

## 0.204.2 - 2026-11-22

### Changed

- readme: install ghdag before issuesmith[ghdag] extra

## 0.204.1 - 2026-11-22

### Changed

- readme: restore When the line stops paragraph for develop line

## 0.204.0 - 2026-11-22

### Added

- pins: use ghdag lower bounds instead of git URL pins

## 0.203.10 - 2026-11-21

### Fixed

- engine: prepend newline before reply block emission
- repair: gate reply-block leading newline on buffered content (#7728)

## 0.203.9 - 2026-11-21

### Changed

- bump ghdag to v0.152.2

## 0.203.8 - 2026-11-21

### Added

- dispatch: add step recheck gates when worktree HEAD moves

## 0.203.7 - 2026-11-21

### Changed

- bump ghdag to v0.152.1

## 0.203.6 - 2026-11-21

### Changed

- bump ghdag to v0.152.0

## 0.203.5 - 2026-11-21

### Changed

- readme: sync Public API verbs and pipeline reply blocks

## 0.203.4 - 2026-11-21

### Changed

- bump ghdag to v0.151.1

## 0.203.3 - 2026-11-21

### Changed

- bump ghdag to v0.151.0

## 0.203.2 - 2026-11-21

### Fixed

- dispatch: resolve relative worktree_path against config root

## 0.203.1 - 2026-11-21

### Fixed

- andon: parse fenced YAML by line-anchored closing fence
- repair: use ASCII-only fenced test fixture text (#7639)

## 0.203.0 - 2026-11-20

### Added

- engine: emit and read ghdag reply blocks for pipeline status

### Fixed

- repair: satisfy ghdag import-depth and public status API (#7553)

## 0.202.11 - 2026-11-20

### Fixed

- queue: scope idle gate to config label_namespace

## 0.202.10 - 2026-11-20

### Fixed

- version-bump: skip CJK subjects when CHANGELOG is ASCII-only
- repair: reuse line_has_cjk instead of chr-assembled regex (#7471)
- CP2 review CJK detection semantics
- satisfy source text convention
- repair: avoid \\u escape in external_leak CJK test (#7471)

## 0.202.9 - 2026-11-20

### Changed

- bump ghdag to v0.150.2

## 0.202.8 - 2026-11-20

### Changed

- bump ghdag to v0.150.1

## 0.202.7 - 2026-11-20

### Changed

- bump ghdag to v0.150.0

## 0.202.6 - 2026-11-20

### Changed

- bump ghdag to v0.149.0

## 0.202.5 - 2026-11-20

### Changed

- bump ghdag to v0.148.0

## 0.202.4 - 2026-11-20

### Changed

- bump ghdag to v0.147.4

## 0.202.3 - 2026-11-20

### Changed

- bump ghdag to v0.147.3

## 0.202.2 - 2026-11-20

### Changed

- bump ghdag to v0.147.2

## 0.202.1 - 2026-11-20

### Changed

- bump ghdag to v0.147.1

## 0.202.0 - 2026-11-20

### Added

- queue: drop stopped issues instead of held in_flight marks

### Fixed

- resume: inline worktree discovery for base catch-up
- repair: align stop-release with design and AC tests (#7464)
- address CP2 review findings (#7464)

## 0.201.5 - 2026-11-20

### Changed

- bump ghdag to v0.147.0

## 0.201.4 - 2026-11-20

### Changed

- bump ghdag to v0.146.3

### Fixed

- body_editor: preserve preamble and spacing in upsert_section replace path

## 0.201.3 - 2026-11-20

### Changed

- bump ghdag to v0.146.2

## 0.201.2 - 2026-11-20

### Changed

- bump ghdag to v0.146.1

## 0.201.1 - 2026-11-20

### Added

- tests: treat readme_contract marker failures as warnings in P1

### Fixed

- cp2: address review findings
- cp2: restore the README version raised by publish back to 0.200.2 (#7415)
- readme: revert erroneous version bump from CP2 repair (#7415)

## 0.201.0 - 2026-11-20

### Added

- develop: align reference implement step with run-guarded guards

## 0.200.2 - 2026-11-20

### Added

- review: apply pr_diff tier and pre-gate branch check

## 0.200.1 - 2026-11-19

### Added

- config: support target_remotes for no-PR develop merges

## 0.197.3 - 2026-11-19

### Fixed

- Guarded orders (`run_guarded_output` / review gates): empty stdout or unclassified failures (no stderr, no `failure_class`) pause the engine and return `RetrySignal(ENGINE_TRANSIENT)` up to three times per `GHDAG_TASK_UUID` and template; further attempts surface `review.<step>.engine_error` as before (#7397).

## 0.197.1 - 2026-11-19

### Added

- Reference develop line `prepare` blocks Issues labeled `scope:milestone` with a `decision` andon (`prepare.milestone_parent`) before creating a worktree.

### Changed

- Reference develop line documentation: base reconciliation is via the `verify` `base_freshness` gate only (not `ensure_base_included` on `prepare`).

## 0.197.0 - 2026-11-19

### Changed

- Queue dispatch no longer closes or labels Issues as superseded from title similarity (bump/README SemVer heuristics removed; **`normalize_similar_title` removed**). `deterministic_decision` no longer takes `open_issues`. Hosts that want older-version Issues closed must close them where they are filed.
- Night-window gating for automation `source` values: only built-in `night-queue` / `night-queue-seed` and names listed under `window.extra_sources` in the night-queue seed file are restricted to the configured window. Hosts that relied on another automation source being window-gated must list it under `window.extra_sources`.
- Milestone child cross-repo note wording now refers to the external repository release and the dependency update that pins that version.

## 0.196.0 - 2026-11-19

### Changed

- `lanes.plan`: scan each lane through blocked and busy issues instead of stopping at the first blocker; enqueue order uses ledger priority (`high` / `high_labels`), candidate `depth`, and lane order.
- `lanes.apply`: pass each planned entry's `priority` to `QueueStore.enqueue` (was always `normal`).

### Added

- Lanes ledger keys `high` and `high_labels`; lane plan JSON fields `waits`, `halt`, `quiet`, and report payload `auto_answers`.
- `lanes check --json` via `plan_to_dict`; `lanes report` skips periodic `report_due` while queue is halted or an engine is paused (`quiet`).
- `andon.plan_auto_answers(..., active_issues=)` to skip andons for Issues whose DAG is still running or pending (used by `lanes report`).

## 0.195.6 - 2026-11-19

### Added

- Reference develop line `prepare` / `merge` support hosts with `host_is_repo_checkout: false` (work in an external clone under `paths.external_dir`).

## 0.195.4 - 2026-11-19

### Changed

- **`implementation` LLM env**: strip `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_REPOSITORIES`, and `GITHUB_REPOSITORY` from the child process environment while `ghdag.llm.call()` runs (#7320). **Breaking:** implementation orders can no longer call `issuesmith gh` or authenticated forge APIs from the LLM shell.

### Added

- **`${issue_body_file}`**: when a guarded-order template references this variable and `issue_number` is set, the engine fetches the issue body before the LLM run and passes a temporary file path (#7320).

## 0.195.2 - 2026-11-19

### Fixed

- `design_lint.test_version_exact_assert`: skip files that test this lint so violation examples in their diffs do not fail P1/P3 on the fixing Issue (#7218).

## 0.195.1 - 2026-11-19

### Fixed

- With `host_is_repo_checkout: false`, gates that measure the target tree (`scope_breadth`, `gate-preflight`, the pre-dispatch deletion-reference check, P0) now use the clone of the config `repo` instead of the host root. They used to scan the host's own files for Issues that target the config `repo`.

## 0.195.0 - 2026-11-19

### Added

- `derive_doc_allow_paths`: when a newly failing test names a repository `.md` in source, repair may edit that doc via `derived_allow_paths` (#7125).

## 0.194.4 - 2026-11-19

### Added

- `tests.python_command` lets the `tests` gate launch pytest through a configured command (also used for baseline runs and flaky reruns).

## 0.194.3 - 2026-11-19

### Fixed

- `sync_readme_version`: also replace `version = "<old>"` in README when publish bumps `pyproject.toml`, so Status-table pyproject version strings stay in sync (#7245).

## 0.194.2 - 2026-11-18

### Changed

- Reference develop line (`config extract-line develop`): `prepare` and `verify` now declare the same generic gates as production-style hosts (`deps`, `design_lint`, `ac_format`, `scope_coupling`, `allow_paths_forbidden`, `scope_breadth` on prepare; `base_freshness` and `ac_contract` on verify). Issues without `target_repo` in the leading YAML block stop at prepare until the body is fixed.

## 0.194.0 - 2026-11-18

### Added

- `publish_diff` worktree gate: same pyproject version-line and exact version-assert checks as publish, on the branch diff including uncommitted and untracked changes (#7031).

### Changed

- `design_lint.test_version_exact_assert`: violations name the matching test file and added line content (#7031).

## 0.193.5 - 2026-11-18

### Fixed

- `design_lint.test_version_exact_assert`: pattern d (RHS semver pin) requires a three-part version string so two-part literals such as Slack `thread_ts` are not flagged (#7052).

## 0.193.0 - 2026-11-17

### Added

- Bundled reference develop line under `issuesmith.lines.develop` (step modules, hooks, and packaged wiring files).
- `python3 -m issuesmith config extract-line <name> <dir>` writes reference-line wiring into a host repository.
- `issuesmith doctor` check `step_modules` imports each configured `steps.<id>.module` and verifies `run` is callable.

### Changed

- **BREAKING:** Removed `workflows/develop/` from the repository. Step modules are `issuesmith.lines.develop.prepare` / `implement` / `verify` / `review` / `merge`; runner hooks are `issuesmith.lines.develop.hooks`. Extract `issuesmith.yaml` and `workflows/issuesmith.yml` with `config extract-line develop`.

## 0.192.1 - 2026-11-17

### Fixed

- ``tests`` gate: pytest subprocess no longer inherits the host ``ISSUESMITH_CONFIG`` so worktree runs use the worktree tree's config discovery (same as post-merge M1).

## 0.192.0 - 2026-11-17

### Fixed

- `PrScopeGate` auto-removes untracked worktree files that match `forbidden_pr_paths` via `fix`, instead of raising a non-repairable `pr_diff_scope.forbidden_path` violation.

## 0.191.3 - 2026-11-17

### Added

- Convention test forbidding host repository and owner names in `src/issuesmith` comments and docstrings.

### Changed

- Comments and docstrings in core package modules no longer reference the host repository or owner.

## 0.191.2 - 2026-11-17

### Removed

- **BREAKING:** `paths.brake_state` is no longer read; set engine pause state via `paths.quota_state` only. Configurations that still set `paths.brake_state` raise `ConfigError`.
- **BREAKING:** Top-level `sections` and `sub_design_subsections`, and `scope_size` vocabulary keys `delete_words`, `new_words`, `sub_plan_header`, and `no_deps_word`, are no longer accepted in `issuesmith.yaml`. Move them into a `language_pack` file; any of these keys raises `ConfigError` whether or not `language_pack` is set.

## 0.191.0 - 2026-11-17

### Changed

- Usage errors for `queue`, `engine`, `metrics rework`, `smoke`, `publish`, and `version-bump` use the shared `error[<CODE>]:` + `hint:` stderr contract (via `issuesmith.cli_errors`). `queue` runtime failures now include codes (`NOT_FOUND`, `CONFLICT`, `INVALID_VALUE`, `FAILED`); new code `CONFLICT` (exit 1) when an in-flight release is blocked by a running DAG.

## 0.190.8 - 2026-11-17

### Fixed

- Host-repository scope measurement and default `target_repo` follow configured `repo` instead of a hardcoded slug.

## 0.190.7 - 2026-11-17

### Added

- Reference develop line: `workflows/develop/develop_hooks.py` (`DevelopLineHooks`) posts an Issue comment when a line task fails; use `python3 -m ghdag run jobs/exec.jsonl --hooks develop_hooks`.

## 0.190.6 - 2026-11-17

### Added

- `ISSUESMITH_FETCH_TIMEOUT_SEC` (default 300s) caps each base `git fetch` during P0; `fetch_base_or_raise` errors now include the failure reason after the remote/ref prefix.

### Fixed

- After the fetch-lock wait expired, P0 could remove another process's `issuesmith-fetch.lock`; only the process that acquired the lock removes it now.

## 0.190.5 - 2026-11-17

### Added

- `pin_packages`: optional list of package names for the `pin_bump` gate (defaults to `installs` keys when omitted).

## 0.190.4 - 2026-11-17

### Changed

- B1 `verify: design_doc` (`collect_violations`) now evaluates host-declared issue-input gates listed in any step's `requires`, so P0-only policy gates run during design verification. Refs sumipan/nexus#6332.

## 0.190.0 - 2026-11-16

### Added

- `installs`: the value `"@env"` makes `pins_landed` read the installed version from the running environment via `importlib.metadata` instead of `git describe`.

## 0.189.31 - 2026-11-16

### Removed

- The `pyproject_no_direct_pin` doctor check (direct ghdag pins in the host `pyproject.toml` are no longer rejected).

### Fixed

- `issuesmith doctor` no longer requires `ghdag.dag.WAIT_QUOTA_COMPANION_RE` (that name is not exported from `ghdag.dag`).

## 0.189.30 - 2026-11-16

### Added

- Reference develop line under `workflows/develop/` (ghdag workflow, dispatch templates, `develop_line.*` step modules, and acceptance tests). Refs sumipan/nexus#6614.

## 0.189.27 - 2026-11-16

### Fixed

- `design_lint.test_version_exact_assert`: limit semver RHS matching to 1–4 digits per component so Slack `thread_ts` literals are not flagged. Refs sumipan/nexus#7057.

## 0.189.25 - 2026-11-16

### Changed

- P0 `ensure_base_included`: on rebase conflict, discard and reset to `origin/<base>` when the current branch is not on the remote; otherwise keep the `p0.base_rebase_conflict` andon. Refs sumipan/nexus#6687.

## 0.189.23 - 2026-11-16

### Changed

- Replace `datetime.now` in eleven engine, lanes, and queue tests with fixed instants (T13 wall-clock convention). Refs sumipan/nexus#6197.

## 0.189.15 - 2026-11-16

### Changed

- `LintGate.check` reports only ruff violations that are new on the branch; violations already present on the baseline ref for the same file are skipped (line-content key, not row number). Refs sumipan/nexus#6670.

## 0.189.0 - 2026-11-16

### Removed

- **BREAKING:** `DagDeferredEvent`, `DagState.deferred_step` / `deferred_uuid`, and `DagStatus` value `"deferred"`. Done markers with body `DEFERRED` are no longer read as deferred; they follow `ghdag.io.done.interpret_done` like other unknown markers (typically `failed`). `REQUIRED_UPSTREAM_APIS` no longer requires `LEGACY_DONE_DEFERRED`.

## 0.188.11 - 2026-11-15

### Added

- `host_is_repo_checkout` configuration key. Refs sumipan/nexus#6836.

## 0.188.3 - 2026-11-15

### Added

- `queue doctor --json` returns queue health as one JSON object (`ok`, orphan ids, untracked Issue numbers, blocked dispatch count). Refs sumipan/nexus#6780.
- `engine show --json` returns effective role routes as `state_source` plus a `roles` list. Refs sumipan/nexus#6780.
- README **Output contract** documents error codes (`error[<CODE>]:`) and `--json` command shapes. Refs sumipan/nexus#6780.

## 0.188.2 - 2026-11-15

### Changed

- `ENGINE_ERROR` from the LLM route now pauses the engine for 10 minutes and returns `WAIT_QUOTA` via `RetrySignal(ENGINE_TRANSIENT)` instead of failing the step immediately. Refs sumipan/nexus#6604.
- `run_guarded_output` appends `ENGINE_STDERR_TAIL` and `ENGINE_FAILURE` lines on non-zero engine exits so review gate messages retain failure classification.
- `review.<step>.engine_error` andon decisions include `resume_from_<step>` as the first option.

## 0.188.1 - 2026-11-15

### Removed

- **BREAKING:** `engines.<role>.allowed`, `default_model`, and `light_model`. Configure ordered `[engine, model]` routes under `heavy` and optional `light` instead. Example migration:

```yaml
# before
engines:
  design:
    allowed: [claude, codex]
    default_model:
      claude: claude-opus-4-6
      codex: gpt-5.6-sol
    light_model:
      claude: claude-sonnet-4-6
      codex: gpt-5.5

# after
engines:
  design:
    heavy:
      - [claude, claude-opus-4-6]
      - [codex, gpt-5.6-sol]
    light:
      - [claude, claude-sonnet-4-6]
      - [codex, gpt-5.5]
```

- **BREAKING:** `issuesmith.engine.DEFAULT_MODELS` and `DEFAULT_LIGHT_MODELS`. Use `HEAVY_ROUTES` / `LIGHT_ROUTES` or `route(role, tier)`.
- **BREAKING:** `build_route(allowed=, heavy_model=, light_model=)`. Pass `heavy` / `light` route sequences and `selected_light_model` instead. Refs sumipan/nexus#6682.

## 0.188.0 - 2026-11-15

### Fixed

- Table row splitting treats backtick runs (not single backticks) as inline-code delimiters so cells with nested fence-like spans parse correctly. Refs sumipan/nexus#6247.

## 0.187.0 - 2026-11-15

### Added

- Acceptance-criteria YAML contract key `greps_must_be_empty`: evaluated deterministically in `ac_format` (shape and base-branch allow_paths overlap) and `ac_contract` / `run_checks` (worktree grep). Refs sumipan/nexus#6431.

## 0.186.1 - 2026-11-15

### Changed

- Requires loop: violations from issue-input gates no longer launch the worktree repair step; they raise a decision andon with optional `resume_from_<design_step>` (Refs sumipan/nexus#6523).

## 0.185.0 - 2026-11-15

### Removed

- **BREAKING:** CLI aliases `context_hook` and `context-hook` (use `context`).
- **BREAKING:** CLI commands `redispatch`, `apply`, and `ingest-review` (use `resume <issue> --phase <phase>` for phase re-enqueue; stash scripts live in the host tree).
- **BREAKING:** `python3 -m issuesmith.recovery` entry point. Use `requeue_phase` from library code or `resume --phase` from the shell.

### Changed

- `andon` is registered in `cli._HANDLERS`, so the `issuesmith` console script runs `andon` the same way as `python3 -m issuesmith`.
- `recovery.plan` advice commands point at `python3 -m issuesmith resume <issue> --phase <phase>` instead of `redispatch`.

## 0.184.0 - 2026-11-14

### Added

- `issuesmith.engine.route(role, tier=None)` and `issuesmith.verbs.route`: return the ordered (engine, model) candidate route for a role.
- Internal `issuesmith.engine_route.build_route` to assemble `ghdag.llm.call(route=...)` from config order, tier, and pause filters.

### Changed

- `_execute` builds the LLM route via `build_route` and lets ghdag advance on quota/auth/environment failures instead of issuesmith-side fallback swapping.
- Rate-limit retries rebuild the route once (excluding the failed engine and any paused engines) instead of manually picking a single fallback.
- `engines.<role>.allowed` preserves YAML list order (`tuple`, not `frozenset`); duplicate engines raise `ConfigError` at load time.

### Removed

- **BREAKING:** `issuesmith.verbs.ROLE_ENGINES`. Use `route(role)` for the ordered engine list per role.

## 0.183.15 - 2026-11-14

### Changed

- `queue release` accepts in-flight entries of any role, not only design-slot entries (still refuses when the issue DAG is running).

### Added

- `queue release --json` prints a single JSON line with the released issue number, role, and `dispatched_at` on success.

## 0.183.14 - 2026-11-14

### Fixed

- Call `ghdag.llm.call` with `route=[(engine, model), ...]` (ghdag 0.134.5 removed `engine`, `model`, and `fallback_candidates`). The role engine and its fallback candidates are passed as one ordered route; rate-limit and environment-error retries pass a single-entry route.

## 0.183.11 - 2026-11-14

### Changed

- README positioning and `pyproject.toml` description describe issuesmith as an agent-first software-factory suite; Quick Start uses a host step module name and documents extension points for `steps.<id>.module`.

## 0.183.9 - 2026-11-14

### Added

- `andon_answered` metrics rows record `action` and `answered_by` (`human`, `agent`, `rule:<name>`, or `observe`); `andon answer` accepts `--by human|agent`; `answer()` accepts keyword `answered_by` (default `human`).

## 0.183.4 - 2026-11-14

### Changed

- Issue host resolution in `issuesmith gh` issue creation, `context_hook`, and `ac_complete_entry` uses `issuesmith.yaml` `repo` instead of ghdag's fixed default repository.

## 0.183.0 - 2026-11-13

### Added

- `issuesmith.verbs.children`: `plan_children`, `create_child`, `validate_children`, and `widen_allow_paths` with `ChildPlan` / `ChildPlanEntry` / `ChildPlanError` for milestone split-plan orchestration.
- Re-export worktree helpers (`WorktreeError`, `ensure_base_included`, `block_design_only_issue`, `resolve_base_ref`) and acceptance verbs on `issuesmith.verbs`.

## 0.180.3 - 2026-11-13

### Changed

- `issuesmith gh` delegates to `python -m ghdag.github_cli` via a child process instead of importing the non-public `ghdag.github_cli.cli_main` Python entry point.

## 0.180.2 - 2026-11-12

### Added

- `issuesmith.forge` re-exports `ForgePort`, `GitHubApiError`, `GitHubClient`, `LocalForge`, and `get_forge` from `ghdag.forge` (same objects; no wrapper).

## 0.180.1 - 2026-11-12

### Changed

- Document the six-module public import surface in README (`issuesmith.contract`, `issuesmith.verbs`, `issuesmith.gates`, `issuesmith.config`, `issuesmith.andon`, `issuesmith.queue`).
- Re-export step-runner symbols on `issuesmith.verbs`: `run_guarded`, `run_verified`, `exec_file`, `resolve`, `ROLE_ENGINES`, and `map_step_result` (same objects as in `issuesmith.engine` / `issuesmith.ops.dispatch`).

## 0.178.23 - 2026-11-12

### Fixed

- `issuesmith.engine` and `issuesmith.queue_triage` use the single `ghdag.llm.call` (ghdag v0.132.0 removed `call_managed` / `call_text` / `ManagedResult`). Per-engine permissions are passed with `permission_overrides` instead of patching ghdag at run time.
- `issuesmith doctor` resolves the shell adapter through `ghdag.pipeline.get_command_adapter` (the old `ghdag.workflow.engine` module no longer exists).

## 0.178.20 - 2026-11-12

### Fixed

- `issuesmith.engine` imports again with ghdag v0.130.x: it now uses `Permission` and the `permission=` keyword instead of the removed `LLMCapabilities` / `capabilities=`.
- Queue redispatch passes `--exec-jsonl` to `ghdag trigger` (the old `--exec-md` flag was removed in ghdag v0.129.0).

## 0.178.2 - 2026-11-11

### Changed

- ghdag imports use one-level public paths (`ghdag` / `ghdag.<package>` only); deep paths and shim modules are forbidden via conventions test (#6321).

## 0.178.0 - 2026-11-10

### Changed

- `issuesmith.body_editor` implements H2 section helpers locally; gate code imports `Violation` from `issuesmith.gate_registry` instead of ghdag (#6349).

## 0.176.4 - 2026-11-10

### Changed

- observe policy: `issue_stall` and `orphan_exec` emit `WaitAction` only (no andon); suppress `dag_terminated` observe andons when the same issue already has an open pipeline (non-`observe:`) andon (#6328).

## 0.176.3 - 2026-11-10

### Fixed

- `pin_bump.in_feature_issue` matches design clauses that name a dependency and a mismatched version together; clauses that cite only the `requires_pins` version, or put the package name and version in separate clauses, no longer count as pin changes (nexus#6330).

## 0.176.2 - 2026-11-10

### Fixed

- `pin_bump.in_feature_issue` fires only on design lines that name the pin itself (the word `pin` / `pins` / `pinned`, or a `<pkg> @ git+...` reference) next to a version. A dependency name next to a version number (the version a design ports from, or the repo's own version on the same line) no longer counts as a pin change (nexus#6325).
- The `pin_bump.in_feature_issue` fix hint no longer tells recovery to remove `pyproject.toml` from `allow_paths` when the change table edits `pyproject.toml`; that advice made recovery oscillate with `milestone_subdesign.file_union_missing_in_parent`.

## 0.176.1 - 2026-11-10

### Removed

- `publish.post_bump_tests` gate: publish no longer runs pytest on tests matching CHANGELOG/README/pyproject after a version bump (#6309).

## 0.176.0 - 2026-11-10

### Fixed

- `test_version_exact_assert` evaluates only added lines of `.py` files under `tests/`, and ignores `count(...) == 1` inside strings and comments, so unchanged context lines, docstrings and `.diff` fixtures no longer pair with an added git pin (#6242).

### Removed

- **BREAKING:** compatibility shim modules `issuesmith.cp1_gate`, `issuesmith.m2_gate`, `issuesmith.b1_verify`, `issuesmith.gates.m2`, `issuesmith.gate_rules.cp1`, `issuesmith.gate_rules.m2`, `issuesmith.gate_rules.b1_ac_format`, `issuesmith.gate_rules.b1_migration` and `issuesmith.gate_rules.b1_milestone_subdesign`. Import `issuesmith.design_lint_entry`, `issuesmith.ac_complete_entry`, `issuesmith.step_verify`, `issuesmith.gates.ac_complete` and the `gate_rules.*_rules` modules instead (#6077).
- **BREAKING:** dead module `issuesmith.gates.m1` (`VersionBehindBaseGate`, no importers) (#6077).
- **BREAKING:** legacy class aliases `Cp1Rules`, `M2Rules`, `B1AcFormatRules`, `B1MigrationRules` and `B1MilestoneSubdesignRules`; use `DesignLintRules`, `AcCompleteRules`, `AcFormatRules`, `MigrationPlanRules` and `MilestoneSubdesignRules` (#6077).
- **BREAKING:** `check_m2` from `issuesmith.gates` and `issuesmith.gates.ac_complete`; use `check_ac_complete` (#6077).
- **BREAKING:** the `P0_FETCH_LOCK_WAIT` environment variable fallback and its `DeprecationWarning`; only `ISSUESMITH_FETCH_LOCK_WAIT` is read (#6077).

## 0.175.3 - 2026-11-10

### Fixed

- `scope_coupling.deletion_reference_uncovered` matches the parent-package module key only when the import names the deleted module, so importers of sibling modules are no longer reported as referrers (#6233).

## 0.175.2 - 2026-11-10

### Fixed

- `test_version_exact_assert` reads the `==` right-hand side with the Python tokenizer, so semver strings inside other string literals are not treated as exact version asserts (#6203).

## 0.175.1 - 2026-11-10

### Fixed

- Queue dispatch holds `low` requests while a `high` request is still waiting (`priority_barrier`) (#6254).

## 0.175.0 - 2026-11-10

### Added

- Metrics JSONL: `serialize_violations`, optional `violations` on `requires_repair`, and per-try `verify_check` events from design-doc verify (`step_verify`). Rework aggregation recognizes but does not count `verify_check` (#6207).

## 0.174.7 - 2026-11-10

### Fixed

- Use text stream-json capabilities for Claude `call_managed` so review prose keeps `PIPELINE_STATUS:` markers (#6282).

## 0.174.6 - 2026-11-10

## 0.174.2 - 2026-11-09

### Fixed

- Publish version bump now syncs current-version references in `README.md` (`v<old>`, `@v<old>`, `` `<old>` ``; `since v<old>` lines kept) and commits them with the bump (#6236).
- `publish.post_bump_tests` runs after every bump commit (not only CHANGELOG folds) and re-runs tests mentioning `CHANGELOG`, `README` or `pyproject` (#6236).

## 0.174.1 - 2026-11-09

### Added

- T13 wall-clock convention ratchet (`tests/conventions/test_no_wallclock_in_tests.py`, `known_wallclock_tests.txt`) and a suite-wide pytest timeout of 300 seconds via `pytest-timeout`.

## 0.174.0 - 2026-11-08

### Changed

- Share publish bump commit detection across `PrScopeGate`, P0 / P1 base sync, and publish via `issuesmith.bump_commits` (#6177).

## 0.173.0 - 2026-11-08

### Added

- `rule_ids` normalization helpers and concept-name gate entry modules (`design_lint_entry`, `ac_complete_entry`); `check_ac_complete` in `issuesmith.gates`.

### Changed

- **BREAKING:** `engine.check_state` validates workflow shell/bash alignment for `steps.<id>.module` declarations instead of a fixed `IMPLEMENTATION_STEP_IDS` set.
- **BREAKING:** `recovery.plan` recovery hints use `issuesmith resume --from <step>` (not `recover`).
- **BREAKING:** STALE_BASE operator text derives the `--from` step from the phase `steps` list after the failing step.
- Removed implicit default done/recover step ids from engine dispatch configuration; hosts declare steps in `issuesmith.yaml`.

### Deprecated

- Compatibility shims `issuesmith.m2_gate`, `issuesmith.cp1_gate`, `issuesmith.gates.m2`, `issuesmith.gate_rules.m2`, `issuesmith.gate_rules.cp1`, and `issuesmith.b1_verify` (use concept-name modules; removed next minor).
- `P0_FETCH_LOCK_WAIT` (use `ISSUESMITH_FETCH_LOCK_WAIT`).

### Removed

**BREAKING:** Drop the `recover` CLI and `issuesmith.recovery recover` subcommand (`resume --from` is the only path). Remove `run_sub1_create`, CP1 hold-comment scraping, `B1_RECOVERY:` markers, and unused `language` dead keys. Callers migrated on the prior `FutureWarning` path (`resume` registered in #3566; see https://github.com/sumipan/issuesmith/pull/318, commit `7f79f2dbb5219c67f65110888d1aac892d9821ec`). Host step modules should use `issuesmith dispatch <step>` (sets `ISSUESMITH_CALLER_STEP` for STALE_BASE hints) or pass `caller_step` to `ensure_base_included`.

## 0.170.0 - 2026-11-07

### Removed

**BREAKING:** Drop deprecated CLI aliases `cp1-gate`, `m2-gate`, and `b1-verify`; undeclared `tier` / `verify` no longer fall back to `issuesmith.<id>_tier` / `issuesmith.<id>_verify`. Remove gate registry ids `cp1`, `m2`, `b1_ac_format`, `b1_migration`, and `b1_milestone_subdesign` (use `design_lint`, `ac_complete`, `ac_format`, `migration_plan`, and `milestone_subdesign`). Remove `issuesmith.b1_tier` and `issuesmith.cp2_tier` modules (sumipan/nexus#6073).

## 0.169.12 - 2026-11-06

### Changed

- Split the ten test modules over 1,000 lines into responsibility-scoped modules of at most 800 lines each, with no test added or removed (TESTING.md T8, nexus #5969).

## 0.169.11 - 2026-11-06

### Fixed

- TestsGate baseline worktrees use `merge-base(HEAD, origin/<base>)` instead of the
  moving `origin/<base>` tip so failures fixed on base during a long pytest run are not
  misclassified as new (#5952).

## 0.169.10 - 2026-11-06

### Changed

- Tests: rename issue/AC-numbered tests and replace source pins and mock-call assertions with behaviour checks in top-level tests (test_ac_contract to test_p0_worktree).

## 0.169.9 - 2026-11-06

### Fixed

- `references_must_resolve` expands glob values with the same `_matching_paths` logic as
  `paths_must_exist`, so settings such as `ledger_globs: tests/conventions/known_*.txt`
  no longer fail M2 when matching files exist (#5915).

## 0.169.7 - 2026-11-04

### Changed

- Align `tests/` subdirectory tests with TESTING.md T1-T5 (#5966).

## 0.169.6 - 2026-11-04

### Changed

- Align root-level tests (second half of `tests/` alphabetically) with TESTING.md T1-T5 (#5965).

## 0.169.2 - 2026-11-01

### Fixed

- Deletion reference gate searches root-level config files (``pyproject.toml``, etc.) for
  string references to deleted paths (#5886).

## 0.169.1 - 2026-11-01

### Fixed

- B1 and M2 `run_checks` reject `references_must_resolve` entries that are not a single
  relative file path (e.g. `A -> B` link notation) before existence checks, with
  auto-fixable `b1_ac_format.reference_entry_invalid` (#5885).

## 0.169.0 - 2026-11-01

### Fixed

- `PrScopeGate` treats allow_paths-outside tests and ratchet ledgers as derived when they
  reference in-scope changes or exist on base, without requiring a pytest failure in the
  same generation (#5884).

## 0.168.0 - 2026-11-01

### Fixed

- P1/M1 base freshness fetch retries transient ``origin/<base>`` ref-lock failures
  with the same lock and backoff as P0, and reports exhausted transient failures
  as non-repairable ``base_freshness.fetch_transient_exhausted`` (#5907).

## 0.167.4 - 2026-10-31

### Added

- Add TESTING.md with the project's testing policy.

## 0.167.3 - 2026-10-31

### Fixed

- Stall andon resolves phase from the active queue request, then in-flight
  entry `phase`, then role mapping — fixing develop work mis-reported as `sub`
  when `sub` is declared before `develop` (#5805).

## 0.167.2 - 2026-10-31

### Fixed

- Tests gate mapped pytest runs collect every mapped failure in one evaluation (removed `-x`) so repair receives all new failures at once (#5787).
- Requires repair loop distinguishes no-progress rounds from total repair count: strict-subset progress no longer consumes `repair.max`, churn and safety limits include `repairs=` / `no_progress=` in decision andon summaries (#5787).

## 0.167.1 - 2026-10-31

### Fixed

- Milestone promotion builds structured AC with `paths_must_not_exist` for deletion
  rows; B1 verify rejects delete rows listed in `paths_must_exist` and requires
  sub-plan dependencies when a sibling sub owns deletion referrers (#5750).

## 0.167.0 - 2026-10-31

### Added

- B1 Verify gate `change_table_scope`: each change-table row must fall within
  `allow_paths` or `host_allow_paths`.

### Fixed

- `pin_bump` no longer flags pin-only Issues (change table limited to
  `pyproject.toml` and `tests/` under `target_repo`) as feature Issues.

## 0.166.0 - 2026-10-30

### Added

- `steps.<id>.tier` and `steps.<id>.verify` in config; `issuesmith.step_tier` and `issuesmith.step_verify` CLI backends.
- Concept gate ids `design_lint`, `ac_complete`, `ac_format`, `migration_plan`, and `milestone_subdesign` (aliases of the previous ids).

### Deprecated

- CLI entry points `cp1-gate`, `m2-gate`, and `b1-verify` (use `issuesmith gate-preflight` / `issuesmith verify`).
- Undeclared `tier` / `verify` routing through `issuesmith.<step_id>_tier` / `issuesmith.<step_id>_verify`.
- Gate ids `cp1`, `m2`, `b1_ac_format`, `b1_migration`, and `b1_milestone_subdesign` (use the concept names above; removed in the next minor).

## 0.165.0 - 2026-10-29

### Fixed

- ``engine._execute`` converts a final ``QUOTA_EXHAUSTED`` ``ManagedResult`` into
  ``RetrySignal(QUOTA_PAUSED)`` after metrics are recorded, so dispatch can enter
  ``WAIT_QUOTA`` instead of treating the step as a hard failure.
- ``ReviewGate`` maps unstructured review-engine failures to
  ``review.<step>.engine_error`` violations that skip the repair loop.

## 0.164.0 - 2026-10-29

### Fixed

- The ``engine`` CLI converts ``RetrySignal`` to ``PIPELINE_STATUS: WAIT_QUOTA``, the
  ``WAIT_QUOTA: after=... engines=...`` companion line, and exit code 0. Direct Python
  API use of ``_execute()`` still raises ``RetrySignal``. Other runtime errors remain
  ``REJECTED:`` on stderr with exit code 1.

## 0.163.0 - 2026-10-29

### Changed

- Queue halt state is persisted as ``blocks[]`` (scope/kind/reason/until/set_by). Legacy
  ``halt`` / ``halt_scope`` / ``halt_reason`` / ``halt_event`` fields are converted on
  load and no longer written to disk.
- ``queue reset`` no longer clears blocks; use ``queue unblock`` (optional ``--kind`` /
  ``--scope``) to remove queue blocks. ``engine clear`` clears pause sources on the
  quota gate (optional ``--kind``).
- Engine pause detection for dispatch uses ``paths.quota_state`` only; ``paths.brake_state``
  is deprecated for this purpose.

## 0.162.0 - 2026-10-29

### Removed

- **Breaking:** Serial-era `last_issue` gating (`PlanReason.last_issue_not_terminal` /
  `last_issue_fetch_failed`, `QueueSnapshot.last_issue`, `QueueStore.set_last_issue`,
  `status` / `migrate` exposure of `last_issue`, and dispatch/plan waits on the previous
  issue).
- **Breaking:** `queue skip`, `queue reset --keep-last-issue`, `queue audit --offline`, and
  the online GitHub in-flight audit (local store checks only).
- **Breaking:** Legacy halt self-clear in `dispatch_one` when `halt_event` is unset.
- **Breaking:** `milestone_last_issue_terminal_ok` and language pack key `queue.skipped`.

## 0.161.2 - 2026-10-29

### Fixed

- Merge-phase ``closing_pr_exists`` resolves ``target_repo`` from Issue YAML and
  searches that repository for open or merged PRs linked via ``feat/issue-N-*``
  head refs, unqualified ``Refs #N`` / ``Closes #N``, or ``Refs issue_repo#N``.

## 0.161.0 - 2026-10-28

### Breaking

- Remove the queue `last_issue` dispatch gate: `plan` and `dispatch_one` no longer
  wait for the previous dispatch to reach a terminal label. Parallel lanes and
  `in_flight` / `pipeline_not_idle` remain the dispatch limits.
- Remove `queue skip` and `queue reset --keep-last-issue`. `queue reset` always
  clears halt and sets legacy `last_issue` to `None`.
- `queue status` and `queue migrate` no longer read, display, or import
  `last_issue` from night-queue state.

## 0.160.2 - 2026-10-28

### Fixed

- `closing_pr_exists` lookups (`_find_open_prs_closing_issue` /
  `_find_merged_prs_closing_issue`) read the raw `pulls?state=...` list once
  (it carries `body` and `merged_at`) instead of `pulls/{n}` and `pr_get` per
  PR. One `queue.plan` dropped from 352 to 36 GitHub calls (177 s to 24 s); the
  per-minute tick ran plan twice and exhausted the 5000/hour PAT budget.
  Clients without `api_request` keep the per-PR fallback.

## 0.160.1 - 2026-10-28

### Changed

- Queue owns phase progression through terminal labels: after an in-flight phase
  completes, the queue enqueues the next applicable phase with stable
  `queue-chain` seed keys (lane backlog not required). Milestone parents still
  defer to milestone chain on draft completion; `advance_when` gates dispatch
  only, not enqueue.

## 0.160.0 - 2026-10-28

### Breaking

- Requires ghdag >= 0.106.0 (both ghdag pins move from v0.105.0 to v0.106.0). A `RetrySignal` no longer calls `QuotaGate.defer` or prints `PIPELINE_STATUS: DEFERRED`, which ghdag 0.106.0 fails as `LEGACY_DEFERRED_UNSUPPORTED`. dispatch now prints `PIPELINE_STATUS: WAIT_QUOTA` and `WAIT_QUOTA: after=<iso8601 or empty> engines=<a,b>` (the role's engines, or every configured engine when the role is unknown); ghdag pauses those engines and leaves the task pending. `handle_retry_signal` no longer accepts `quota_gate` (sumipan/nexus#5757).

### Changed

- The upstream API doctor (`REQUIRED_UPSTREAM_APIS`) drops `QuotaGate.defer`, `QuotaGate.release_ready` and `DONE_DEFERRED`, and requires `LEGACY_DONE_DEFERRED`, `PIPELINE_WAIT_QUOTA` and `WAIT_QUOTA_COMPANION_RE`.
- `observe` reads a leftover `done/` marker `DEFERRED` through `LEGACY_DONE_DEFERRED`.

## 0.159.1 - 2026-10-27

### Added

- `observe.main_health.halt_on_red` (default `true`): when `false`, main red raises the
  `main_red` andon without halting develop and clears an existing `main_red` halt.

## 0.159.0 - 2026-10-27

### Added

- `queue plan()` / `apply()`: read-only dispatch planning with revision-checked
  `apply()`, and `queue status --json` exposing the plan snapshot for observers.

## 0.158.1 - 2026-10-26

### Added

- `main-health`: persist truncated command output in state as `output_tail` when red,
  with a clearer `reason` when exit is non-zero but no `FAILED`/`ERROR` lines were
  parsed; CLI prints the last 20 lines of `output_tail` for that case.

## 0.158.0 - 2026-10-26

### Added

- `main-health`: persist command stdout/stderr to `issuesmith-main-health.log` next to
  state; when status is red with no parsed failing test IDs, the CLI prints the last
  lines of that log (when it matches the current check).

## 0.157.11 - 2026-10-26

### Fixed

- `main-health`: when the configured worktree path is missing, create a detached
  worktree from `repo_root` (`worktree prune`, `fetch origin <base_branch>`,
  `worktree add --detach`). Callers that omit `repo_root` still get
  `MainHealthError` with `worktree not found` (backward compatible).

## 0.157.10 - 2026-10-25

### Fixed

- `pin_bump` gate: exclude target_repo self version bumps from dependency-pin
  detection; reject self-referential `requires_pins` (`pin_bump.self_requires_pin`)
  so B1 repair cannot strand develop queue on unlandable self pins (#5566).

## 0.157.9 - 2026-10-24

### Added

- `exec_file(..., isolation=...)` keyword argument: forwards an explicit isolation
  request to ghdag `call_managed` on the primary call and all issuesmith-side engine
  fallbacks. Omitted (`None`) preserves existing behavior via ghdag environment
  resolution (#5542).

## 0.157.8 - 2026-10-24

### Fixed

- Rate-limit detection for quota-gate pause now inspects LLM stderr line-by-line
  with stricter patterns (no substring `429` / body-only matches) and records the
  matching line in `reason` as `rate_limit_detected: <evidence>` (#5472).

## 0.157.7 - 2026-10-23

### Fixed

- Andon `answer()` / `answer_if_open()` now release queue `held` marks owned by the
  answered andon id so lane-check no longer reports stopped issues after the andon closes.
- Observe auto-resolve for `dag_terminated` requires latest DAG state `running` or
  `succeeded`; missing execution records alone no longer close the andon.

## 0.157.6 - 2026-10-23

### Changed

- `PrScopeGate`: preserve `pr_diff_scope.forbidden_path` violations instead of
  converting them to `pr_scope.out_of_allow`; dispatch treats that rule as
  non-repairable and raises a `decision` andon without `widen:` options (#5421).

## 0.157.5 - 2026-10-23

### Changed

- Repair: when the repair LLM emits `REPAIR_FAILED`, dispatch raises a
  `decision` andon (`repair.gave_up`) with `widen:` / `split` / `reject`
  options instead of a generic process error (#5444).
- Dispatch: full andon ids use `label_namespace` when `workflow_name` is
  missing or empty (#5444).

## 0.157.5 - 2026-10-23

### Changed

- `derive_test_allow_paths`: include tests that reference one-hop direct src importers
  of changed modules in derived allow_paths (#5351).

## 0.157.1 - 2026-10-18

### Fixed

- `context_hook`: allow Unicode letters in `allow_paths` (NFC-normalized check) so
  non-ASCII file paths in Issue metadata no longer block dispatch (#5427).
- `context_hook`: raise a deduplicated `blocked` andon when YAML metadata security
  validation fails, so silent develop-ready stalls are visible (#5427).

## 0.157.0 - 2026-10-18

### Added

- `allow_paths_forbidden` gate: fail when Issue `allow_paths` / `host_allow_paths`
  overlap host `forbidden_pr_paths` before LLM (sumipan/nexus#5408).

## 0.156.0 - 2026-10-18

### Added

- `scope_size.atomic_phrases`: when a configured phrase appears in the design
  section, B1 scope-size promotion is skipped (same effect as `split: atomic` for
  promotion; sumipan/nexus#5398).

## 0.155.0 - 2026-10-18

### Added

- `observe.workflows` lists non-issuesmith ghdag workflows (e.g. `bump`, `wsl`) for
  `dag_terminated` detection and namespaced andons without touching running labels or
  in_flight (sumipan/nexus#5393).

## 0.152.0 - 2026-10-11

### Removed

- **BREAKING**: the legacy `diary_*` companion aliases kept for one release by #5051 are gone
  (#5065):
  - YAML key `diary_allow_paths` is no longer read (`companion_allow_paths_raw`, SUB1 child
    bodies, `pin_bump`). An issue with only that key runs in single-repo mode
    (`has_host_changes=false`, primary target only). Use `host_allow_paths`.
  - `build_context` no longer returns the context / template variables `has_diary_changes`,
    `diary_worktree_path`, or `diary_allow_paths`. Use the `host_*` keys.
  - `StepContext` drops the fields `diary_worktree_path`, `has_diary_changes`, and
    `diary_allow_paths` (and the `__post_init__` that mirrored them); passing them raises
    `TypeError`. `_context_to_step` ignores these keys in frozen orders.
  - An existing `<pipeline_id>-diary` companion worktree is no longer preferred; the companion
    path is always `<pipeline_id>-host`.

## 0.151.5 - 2026-10-11

### Fixed

- `publish` no longer fails with `git add` rc=128 (`pathspec ... did not match any files`) when
  an allow_paths candidate is already fully staged (e.g. a `git rm` deletion, porcelain `D `).
  Paths whose porcelain Y column is blank are left out of `git add` and committed from the
  index as-is (#5207).

## 0.151.4 - 2026-10-10

### Added

- `steps.<id>.review.optional_variables` (list of non-empty strings, default empty). `ReviewGate`
  fills any listed variable missing from the frozen order's `k=v` arguments with an empty string
  and logs one `[issuesmith-review] ... filled empty: ...` line to stderr, so orders frozen before
  a review template gained a variable no longer fail CP2 with an undefined-variable error.
  Unlisted undefined variables still raise as before (#5143).

## 0.151.3 - 2026-10-10

### Changed

- `derive_test_allow_paths` reference keys (condition C) now also include the parent
  directories of added / deleted / renamed paths vs `origin/<base>` (untracked adds included;
  `M` and root-level paths excluded) as substring keys, and the public `def` / `class` names
  (outer ones too) enclosing changed lines of `.py` files as word keys. Directory-glob and
  `__code__.co_consts` tests broken by a design-conformant change become repairable (#5134).

## 0.151.2 - 2026-10-10

### Added

- `publish.post_bump_tests` gate: when a publish bump commit in range folded `CHANGELOG.md`,
  P3 re-runs the Python tests that reference `CHANGELOG` (`git grep` over `tests/**/*.py`)
  before push and returns `P3_GATE_FAILED` on failure, timeout, or unreadable history.
  `version-bump` prints `CHANGELOG_FOLDED: <version>` when it folds Unreleased.

## 0.151.1 - 2026-10-10

### Changed

- Queue dispatch and `queue status` treat open PRs as synthetic `allow_paths` occupancy
  (alongside `in_flight`), including self-exclusion for the candidate Issue and
  `via open PR #N` wait reasons.
- P0 `ensure_base_included` rebase conflicts raise `andon(decision)` with
  `rule_id=p0.base_rebase_conflict` and resume/restart options instead of posting
  a stale-base Issue comment.

## 0.151.0 - 2026-10-10

### Added

- `deps_format` gate: dependencies-section format checks (`deps.unparsed_dependency_section`)
  without forge calls; registered for `steps.*.requires` and B1 Verify (`deps_format` in
  `b1_verify._GATES`).

### Changed

- `unparsed_dependency_refs(..., self_issue=)` excludes the Issue's own number from unparsed
  refs; `check_issue`, `DepsGate`, `deps_format`, and `deps_terminal` pass the issue number.
- `deps.unmerged` on steps whose phase uses `advance_when: [deps_terminal]` is no longer sent
  to the repair step; phase admission waits on the same dependencies instead.

## 0.150.0 - 2026-10-10

### Added

- `importer_import` gate: imports every importer of a modified, deleted or renamed module
  without test stubs and reports `ImportError` / `ModuleNotFoundError` / `AttributeError`
  as `importer_import.import_error` (repairable, worktree input).

## 0.149.0 - 2026-10-10

### Added

- `ac_contract` gate: evaluates `paths_must_exist` and `paths_must_not_exist` from the
  issue acceptance contract against the P1 worktree (repairable, worktree input).

## 0.147.0 - 2026-10-10

### Added

- Host companion naming: Issue YAML `host_allow_paths`, context variables `has_host_changes` / `host_worktree_path` / `host_allow_paths`, and matching `StepContext` fields. Legacy `diary_*` keys and context fields are still emitted with the same values for one release. `path_env_prefixes` in `issuesmith.yaml` replaces the hard-coded host environment-variable prefix in the SUB1 path exclusion.

### Deprecated

- `diary_allow_paths` (YAML), context `diary_*` / `StepContext` `diary_*` fields, `-diary` worktree path for new pipelines (existing `-diary` directories are still used when present), and the host-specific avoidance lint patterns will be removed in the next Y bump.

## 0.146.1 - 2026-10-10

### Breaking

- Built-in Issue-body vocabulary is English (nexus #4469). Without a `language_pack`, sections, sub-design subsections, the sub-design header (`#### Sub<N>:`) and change-table columns are read with the `issuesmith.language.EN` words; the previous built-in Japanese defaults are gone. Hosts that write Issues in another language must set `language_pack:` (see README "Language packs") before upgrading.

### Deprecated

- `sections`, `sub_design_subsections` and `scope_size.delete_words` / `new_words` / `sub_plan_header` / `no_deps_word` in `issuesmith.yaml` emit a `DeprecationWarning`. Without `language_pack` they still override the `EN` fields (same results as before); with `language_pack` they are ignored. They will be removed in the next release.

### Added

- `concurrency.max_dispatch_per_tick` (default `1`): one queue tick (`dispatch_one`) can start several requests, up to this number, while each engine still stops at its `per_engine` limit. Later candidates in the same tick see the new in_flight entries (slot counts and allow_paths conflicts). Serial concurrency (`default: 1` without `per_engine`) keeps one per tick. `DispatchResult.started` lists every request started in the tick; `issue` / `label` / `request_id` still describe the first one.
- Language packs (nexus #4469): `issuesmith.language.LanguagePack`, the English pack `EN` (the only pack shipped) and `load_language_pack()`. `issuesmith.yaml` `language_pack: <path>` (relative to the config file) replaces every field; unknown / missing keys, wrong types and a `messages` key set that differs from `EN` raise `ConfigError`. The resolved pack is `get_config().language`; `sections`, `sub_design_subsections` and `scope_size` vocabulary are derived from it. The pack defines the Issue-body vocabulary and the GitHub-posted text (`messages`, keyed `<module>.<id>`) that later releases read from it.
- `contract.sub_header_re()` builds the sub-design header regex from the configured pack. `SUB_HEADER_RE` is now a lazy object that delegates to it (importing `issuesmith.contract` still does not load the config).
- `TestsGate` reruns newly failing tests on the branch worktree up to `tests.flaky_reruns` times (default `2`; set `0` to disable). Tests that pass on any rerun are recorded as `tests.flaky` (severity `warn`, non-blocking) instead of blocking the pipeline with `tests.pytest_failure` (nexus #3922).
- `evaluate_requires()` now classifies violations whose severity is not `fail` into `RequiresResult.warnings` instead of `blocking`, so `tests.flaky` and other warn-level gate results do not launch the repair loop (same treatment as `b1_verify` #4076).

### Changed

- Queue triage rejects `phase=develop` requests for Issues labeled `scope:milestone` before `develop-ready` is applied, so milestone parents never reach P0 (`MILESTONE_BLOCKED`) via the queue (nexus #3942).
- `scope_size.measure_size()` aggregates sibling directories that share a hyphenated basename prefix (e.g. `.agents/skills/source-command-*/`) into one concern at the grandparent directory, and no longer counts root-level files as concerns (nexus #3942).
- `milestone_consistency.label_missing` is no longer auto-fixable; split-plan bodies require an explicit human decision before `scope:milestone` is added (nexus #3942).

- Queue intake YAML validation now returns `repair` instead of terminal `rejected` for post-draft requests (nexus #4238). `contract.validate_frontmatter()` centralizes the check; `deterministic_decision()` runs it only when `phase != draft` and `issuesmith:draft-done` is present. `_apply_repair()` redispatches draft via `queue-repair`, keeps the original request active with `repair_count`, and rejects only after `MAX_REPAIR_PER_REQUEST` (1). Draft requests with missing YAML are kept so B1 can fix the body. LLM triage no longer rejects for YAML reasons (`is_yaml_reject_reason` downgrades to keep).

### Fixed

- Language packs: fields missing from a pack, and keys missing from its `sections` and `messages`, now fall back to `EN` instead of raising `ConfigError`. Unknown keys and invalid supplied values still raise. A host pack without `out_of_scope_heading` made every process that loads the config exit on v0.127.0 (nexus #4575).
- `publish` bump detection now scans all of `origin/<base>..HEAD` instead of only consecutive bump commits at HEAD. `_bump_versions_in_range()` collects publish-made `chore: bump version to ...` subjects anywhere in the range; `_strip_bump_version_lines()` removes their `pyproject.toml` `version =` hunks from the cumulative diff before CP1 gates, and `_maybe_bump_version()` skips re-bumping when any such commit exists. CP2 FAIL → P1 re-run no longer fails `cp1.version_line_in_diff` on publish's own bump or double-bumps the version (#3922 / #4351).

- B1 brushup recovery promotes oversized non-milestone Issues deterministically (nexus #4191). `scope_size.too_many_files` / `too_many_concerns` no longer rely on LLM recovery alone: `b1_verify.apply_deterministic_recovery()` rewrites the body via `scope_size.promote_oversized_issue_body()` (split plan + SUB_HEADER_RE sub designs + parent AC stub), applies `milestone_consistency.fix_label_missing()` (label + milestone object), then `normalize_sub_headers` / `relocate_sub_plan`, re-verifies, and only emits `B1_RECOVERY: DONE` when Verify is clean — otherwise reports unresolved `rule_id`s. `auto_fixable=True` milestone_consistency helpers run before any LLM hand-off; remaining non-auto violations are returned as `llm_violations`. FIX_HINT for `b1_milestone_subdesign.sub_count_mismatch` / `milestone_consistency.label_missing` / `scope_size` now asks for SUB_HEADER_RE form (not English `#### Sub N:`), ending the #4189 recovery oscillation. Promotion preserves the leading yaml metadata block (`upsert_section` alone dropped it).

- `b1_ac_format` now validates each `references_must_resolve` entry before M2 (nexus #4170). A new internal helper `_normalize_reference_entry()` in `ac_contract.py` classifies each entry as valid, `symbol_form` (`path::symbol`), or `invalid`. `B1AcFormatRules.check()` reports `b1_ac_format.reference_symbol_form` (severity `fail`, auto_fixable) for `path::symbol` entries — in both string and `{file: "...::..."}` dict form — with a fix hint explaining that the list accepts only file paths or `{file, key_path}` and that symbol existence should be covered by checked AC items and tests. Invalid entries (missing `file` key, extra keys, wrong types, non-list value) are reported as `b1_ac_format.reference_entry_invalid` (severity `fail`, not auto_fixable). Mixed lists report one violation per invalid entry. Issues without `scope:milestone` or `scope:migration` continue to return `[]` unchanged. `ac_contract.run_checks()` also uses the same helper: `path::symbol` entries now FAIL with `unsupported reference form (path::symbol); use a file path or {file, key_path}` instead of `source file not found`, regardless of whether the file portion exists.

- `scope_breadth.too_large` no longer fires for `scope:milestone` parent issues (nexus #4165). Milestone parents contain the union of all sub-issue paths; applying per-issue file/line limits to them always fails by design. `ScopeBreadthRules.check()` returns `[]` immediately when `scope:milestone` is present in `labels`, before any measurement.

- `scope_coupling.deletion_search_keys()` now uses module-path (`tools.bridge.progress`) and slash-path (`tools/bridge/progress.py`) as primary grep keys instead of bare stems (nexus #4165). Bare stems (e.g. `progress`) and their dash→underscore variants are included only when the stem is unique across all tracked files in the target repo (`repo_path` parameter). Without `repo_path` — the call signature for all pre-existing callers — bare stems are omitted on the safe side. `uncovered_deletion_references()` now passes `repo_path` to `deletion_search_keys()`, enabling uniqueness-aware key selection in the gate. This eliminates the false-positive referrers that caused the #4163 recovery oscillation.

- `engine.run_guarded()` now guarantees a newline boundary after the requires loop before emitting `derived_allow_paths:` or any `PIPELINE_STATUS:` line (nexus #4159). A repair step whose stdout ended without a trailing newline caused the heading to be concatenated (`PIPELINE_STATUS: REPAIR_DONEderived_allow_paths:`), which made `CP2._derived_allow_paths_from_p1_result()` miss the block and report scope violations for test files that P1 had legitimately fixed. The fix adds a single `print()` call immediately after `run_requires_loop()` returns. `_derived_allow_paths_from_p1_result()` also switches to `line.rstrip().endswith("derived_allow_paths:")` (tolerates the concatenated form in older results) and logs `CP2: derived_allow_paths from <file>: <N>` to stderr on every read, with an additional warn line when 0 entries are parsed despite the keyword being present.

- `b1_milestone_subdesign.extract_sub_blocks()` no longer absorbs a parent `### Changed Files` (or any H1–H3 heading) that follows the last sub-design block into that sub's text (nexus #4158). A new public function `contract.iter_sub_blocks(text)` returns `(sub_num, block_text)` tuples where each block ends at the earliest of the next sub header, the next `^#{1,3}\s` heading, or end of text — `####` and deeper headings do not terminate a block. `extract_sub_blocks(body)` now delegates to `iter_sub_blocks(get_section(body, design) or "")`, and `contract.sub_block(body, sub_num)` uses the same function so both callers see identical block boundaries. Before, the last sub's block ran to the end of the design section, which caused `file_union_duplicate` when a parent's `### Changed Files` table containing sub-1 and sub-2 paths was placed after the last sub.

- `DagTerminatedEvent` no longer releases `in_flight` (nexus #4137). `RemoveRunningLabelAction` replaces `ReleaseInFlightAction` in the `DagTerminatedEvent` branch of `_evaluate_one`: only the `{ns}:{phase}-running` label is removed; the `allow_paths` lock in `in_flight` is preserved until the DAG recovers (`dag recover` starts a new run), is reset, or is explicitly abandoned. Auto-resolve of the `dag_terminated` andon now fires on the first tick where the event is absent (= DAG recovered and issue still `in_flight`), removing the deferred-until-redispatch wait. `REBASE_CONFLICT` output now includes the SHA and subject of each conflicting `origin/<base>` commit (from `git log --oneline HEAD..origin/<base> -- <conflict_files>`), so the cause can be identified without a manual `git log`.
- `ReleaseInFlightAction` skips `in_flight` release when the target Issue still has an open linked PR (nexus #3895). `execute()` calls `_issue_has_open_linked_pr()` before `remove_in_flight()`; matches use `Closes`/`Refs #N`, `issue-{N}-*` head refs, or `#{N}` in the PR title/body. Defense in depth for any caller that still emits `ReleaseInFlightAction`; `DagTerminatedEvent` itself keeps the lock via `RemoveRunningLabelAction` (#4137).
- P0 branches from `origin/<base>` when it exists (nexus #4111). `steps.p0_worktree.resolve_base_ref()` now prefers `origin/<base>` and falls back to `refs/heads/<base>` (returned as the full ref) only when the remote-tracking ref is missing, e.g. a local-only repo. Before, it preferred local `<base>`, so unpushed auto-commits on a local `main` ended up in the feature branch and `pr_scope` reported them as `out_of_allow`, because `changed_files()` diffs against `origin/<base>...HEAD`.
- `external_leak`: the CJK check for external targets is now fail-closed (nexus #4116). New `gates.worktree.external_target_state(body)` returns `"external"` / `"host"` / `"unknown"` (blank body, unparsable metadata, or no `target_repo`); `is_external_target` is unchanged in behavior. When the target is unknown, `ExternalLeakGate` reports `external_leak.target_unknown` instead of silently passing, and dispatch treats that rule as non-repairable (andon(decision), no LLM repair). Every evaluation logs one stderr line: `[external_leak] cjk: skipped (reason=disabled|host_target|target_unknown)` or `[external_leak] cjk: checked (target=<repo>), <H> CJK line(s) in <M> file(s)`. `run_requires_loop` logs `[requires] issue body unavailable (issue=<N>, reason=<exc>)` when the forge fetch fails with no fallback body, and `[requires] <step> pass: <gate>=<n> ...` on pass.
- B1 Verify handles multi-repo milestone parents (one ```` ```yaml ```` metadata block per repo) (nexus #4076). New `context_hook.parse_issue_metadata_blocks(body) -> list[dict]` returns every yaml block that parses to a dict (`parse_issue_metadata` is unchanged). `b1_milestone_subdesign._allowed_repos` is the union of every block's `target_repo` (+ the host companion repository when any block has `diary_allow_paths`), so a repository column mixing two repos no longer fails `repo_mismatch`; its fix_hint now asks to add a metadata block for the row's repo and keep the existing blocks, instead of rewriting `target_repo` (which made recovery oscillate between repos). `file_union` uses the union of every block's `allow_paths` as the parent path set when the parent has no changed-files section (no more `file_union_missing_in_parent` for every child path). `scope_breadth.root_unavailable` is now `warn`, and `b1_verify.collect_violations` drops violations whose severity is not `fail`. `scope_coupling` deletion search keys skip common file names (`_IGNORE_FILENAMES`: `README.md`, `SKILL.md`, `__init__.py`, …) and common or short stems (`readme`, `skill`, `setup`, …), so deleting `skills/x/SKILL.md` no longer reports dozens of unrelated referrers. `b1-verify <N> --prev-report FILE` (`-` for stdin) adds `b1_verify.oscillation_detected` when a rule_id has more violations than in the previous report.

### Changed

- `b1_verify.collect_violations()` runs milestone contract checks even when `scope:milestone` is absent from labels, if the body contains a split-plan pattern (nexus #4158). A new `assumed_labels(body, labels)` function returns `labels` plus `scope:milestone` when `milestone_consistency` would fire `label_missing` for that body; all gates except `milestone_consistency` receive the assumed labels. `milestone_consistency` still receives the real labels, so `label_missing` continues to fire. With this change, the first verify pass after a milestone promotion shows all milestone-contract violations at once (`b1_milestone_subdesign.sub_count_mismatch`, `cp1.milestone.*`, etc.) instead of revealing them only after `scope:milestone` is added in a subsequent recovery. `cp1.intentional_hold` remains excluded.

### Fixed

- `pr_scope`: the fixture exemption from forbidden patterns now covers `tests/**/fixtures/**` (any nested `fixtures/` directory under `tests/`), not only `tests/fixtures/**`. A `.jsonl` fixture under `tests/scripts/fixtures/` failed P1 as `forbidden_path` and the repair loop could not fix it (nexus #4035). 0.84.3

### Fixed

- `unparsed_dependency_refs` no longer treats a prose mention of the Issue's own milestone parent (a parent-Issue line naming `#N` + "parallel with sub 2 of #N" in the dependencies section) as an unparsed dependency. SUB1-generated children were blocked at dispatch with `deps unparsed` (nexus #4053 / #4056). 0.84.1

### Fixed

- B1 Verify now runs `b1_milestone_subdesign` (nexus #4002). `b1_verify._GATES` ends with `b1_milestone_subdesign`, so an Issue that the verify→recover loop promoted to `scope:milestone` (split plan added, label added) but that still has no `#### Sub N` sub design blocks fails with `b1_milestone_subdesign.sub_count_mismatch` instead of reaching `draft-done` and stopping SUB1's `_parent_design_gate`. Non-milestone Issues are unaffected (the gate returns `[]` without `scope:milestone`). The fix_hints that drive recovery now ask for the sub design blocks too: `scope_size` (design section and `sub_design_subsections` from config, mentions `b1_milestone_subdesign`), `milestone_consistency.label_missing` (label alone is not enough) and `b1_milestone_subdesign.sub_count_mismatch` (was `None`; lists the required subsections). `cp1.py` is unchanged.

- allow_paths conflicts are phase-aware (2026-09-26). `draft` (B1) and `sub` (SUB1) only edit Issue bodies / create child Issues, so a draft / sub candidate no longer waits on overlapping allow_paths, and draft / sub runs in flight no longer block a `develop` candidate. In-flight entries now record `phase` (`QueueStore.add_in_flight(phase=)`); legacy entries with `role: design` and no phase are treated as draft. Before, two brushups touching the same doc waited on each other for nothing.

### Added

- `scope_coupling.data_file_tests` (nexus #3949, default `true`). When a change-table row modifies a data / config file (`.yml` / `.yaml` / `.json` / `.toml` / `.txt`, change type without a delete / move / rename keyword), `_extract_search_keys` adds its file name with extension (e.g. `vcs.yml`) to the required keys, so tests under `search_dirs` that reference it (for example a test comparing every row of `configs/vcs.yml` with an `EXPECTED` dict) fail `scope_coupling.tests_outside_allow_paths` and are added to `allow_paths` by the CP1 autofix. Previously only the stem was an optional (reference-only) key, so B1 could leave such a test out of `allow_paths` and P1 stopped with `IMPL_FAILED`. Set `scope_coupling: {data_file_tests: false}` to turn off only this check; with `enabled: false` it is not evaluated. New field `ScopeCouplingConfig.data_file_tests`.

- `scope_coupling.deletion_reference_uncovered` (nexus #3953). For each change-table row whose change type matches `scope_size.delete_words`, `scope_coupling` runs `git grep` for the file name, stem and module name (`scripts/git-sync.py` -> `git-sync.py` / `git-sync` / `git_sync`) under `tests/` `scripts/` `tools/` of the base checkout and fails (not auto-fixable, one violation per deleted path) when a referrer matches neither `allow_paths` nor `paths_must_not_exist`. B1 Verify, CP1 and P0 requires run it through `ScopeCouplingRules`, also for `scope_mode: internal` and with `scope_coupling.enabled: false` (the flag now turns off only the caller/test coupling check); referrers already added by the coupling autofix are not reported twice. The queue re-runs it before dispatching a `develop` request (comment on the Issue, request stays queued), and when an in-flight Issue is released with `merge-done` it re-checks the open Issues that list it as a dependency and comments on those with uncovered referrers (`gates.dep.dependents_of` / `on_dep_merge_done`, once per dependency). New helpers `deletion_search_keys`, `uncovered_deletion_references`, `check_deletion_references`, `deletion_references_for_body`, `format_deletion_references`. Previously a dependency that merged after the Issue was written could add a test importing the deleted file, and P1's repair stopped on it because the test was outside `allow_paths`.

- `post_merge` kind `manual_check` (`description: str`, required and non-empty) for human verification steps after merge (nexus #3945). `ac_contract.run_checks` no longer fails such an item: it emits a `post_merge_manual_check` record with result `MANUAL` and the description as `detail`, and the new `ac_contract.pending_manual_checks(records)` returns those descriptions so the M2 close comment can list them as pending manual checks. A `manual_check` without a non-empty `description` fails `post_merge_schema`, and `run_checks` now also fails `post_merge_schema` for a `kind` outside `KNOWN_POST_MERGE_KINDS` (`unknown kind: <kind>; allowed: ...`). `b1_migration.post_merge_schema` accepts `manual_check` (missing `description` → `missing required field: description`; empty → `description must be a non-empty string`), and the `post_merge` fix_hint shows a `manual_check` example. A `scope:migration` Issue that needs no install, tag or restart can now state its manual verification in the contract instead of free text (nexus #2972).

- `b1_migration` now validates the contents of `post_merge` / `removed_trees`, not only their presence (nexus #3955). `b1_migration.post_merge_schema` (fail, not auto-fixable) reports items that are not dicts, have a `kind` outside `ac_contract.KNOWN_POST_MERGE_KINDS` (`stable_install` / `tag` / `restart`; the fix_hint lists them with a full example), or miss a field from `ac_contract.POST_MERGE_REQUIRED_FIELDS` (`stable_install`: `repo` / `path`, `tag`: `repo` / `tag`, `restart`: `processes`). `b1_migration.removed_trees_schema` reports non-string `removed_trees` items. Previously a free-text `post_merge` item passed B1 through merge and stopped M2 with a decision andon after the PR was merged (nexus #2972). M2's `ac_contract.run_checks` is unchanged.

- M1 gate `m1.version_behind_base` (nexus #3936). Before merging a CLEAN PR, the M1 step compares the branch's `pyproject.toml` version with `origin/<base>`'s; when it is not ahead (two Issues on the same repo published the same next version in parallel, so the second merge reused the first one's release tag and never got a release), `VersionBehindBaseGate.fix()` merges `origin/<base>` into the branch, re-runs the deterministic version bump against it (branch 0.81.0 / base 0.81.0 → 0.81.1; branch 0.80.0 / base 0.81.0 → 0.81.1), pushes, and M1 re-reads the merge state before merging. A failed fix resets the branch and reports `MERGE_FAILED_STAGES:version_behind_base` without merging. Targets without `pyproject.toml` always pass. `ops.publish` now declares `__all__`, exporting `_run_version_bump` and `_bump_commits_on_top`, plus the public alias `run_version_bump` that the gate imports.

- `external_leak` gate: CJK added-line check for external targets (nexus #3909). With `external_leak.cjk_free_external_targets: true` in `issuesmith.yaml`, a branch whose Issue `target_repo` differs from the host `repo` fails P1's requires with `external_leak.cjk_added_line` (one violation per file, listing the added line numbers) when `origin/<base>...HEAD` adds lines containing CJK characters, literal or `\uXXXX` escaped; pre-existing CJK is ignored. The repair loop then rewrites the lines inside P1 instead of a later publish-time check stopping the pipeline without repair. New helpers `line_has_cjk`, `cjk_added_lines`, `is_external_target`; `ExternalLeakConfig` on the config.

### Added

- Dependency declarations as list items (nexus #3901 / #3905). `dep_extractor.extract_dependencies` now reads `- ` / `* ` / `+ ` / `1. ` / `1) ` items in the dependencies section in addition to table data rows and dependency-label lines (fenced code blocks are skipped). New `unparsed_dependency_refs(body)` returns `#N` refs that the dependencies section mentions without declaring them; `check_dependencies(..., unparsed_refs=)` / `check_issue` return `decision: BLOCK` with `reason: unparsed_dependency_section` (and `unparsed_refs`) before any forge call, `DepsGate` raises `deps.unparsed_dependency_section`, and the queue's phase preconditions refuse the issue. Previously a hand-written section such as `- #3855 (...)` extracted nothing and the dependency gate passed as "no deps" (fail-open), so P1 started on issues whose prerequisites were still open.

- Issue size gate `scope_size` (nexus #3665), run by B1 Verify (`b1_verify._GATES`). It reads only the Issue's change table (no clone) and fails with `scope_size.too_many_files` (counted files > `max_files`, default 8), `scope_size.too_many_concerns` (distinct parent directories > `max_concerns`, default 2) and `scope_size.delete_with_new` (deletion and creation mixed). `tests/` `docs/` `README.md` `CHANGELOG.md` `pyproject.toml` are not counted; `scope:milestone` Issues are skipped. The fix_hint proposes a sub-issue split plan per concern. Configure with top-level `scope_size:` in `issuesmith.yaml` (`ScopeSizeConfig`); set `scope_size: {enabled: false}` to turn it off. The vocabulary of the host's Issue bodies is configurable and ASCII by default: `delete_words` (`["delete"]`) / `new_words` (`["new", "add"]`) classify the change-type cell, `sub_plan_header` / `no_deps_word` shape the split-plan example in the fix_hint.

### Fixed

- `b1_ac_format` rejected the `post_merge` / `removed_trees` keys that `b1_migration` requires in the same AC YAML block, so a `scope:migration` issue could not pass B1 verify at all (`b1_ac_format.yaml_invalid` vs `b1_migration.post_merge_missing`; nexus #3899). Both keys are allowed; `tests/test_b1_verify.py` now runs a complete migration body through every B1 gate.

- Machine-readable andons (nexus #3678). `andon.list_open_records(client)` returns `asdict(Andon)` plus `raised_at` (the andon comment's `created_at`) and `notes`; `andon.note(client, id, key, value)` posts an `<!-- andon-note -->` comment (no label / metrics / resume change; `KeyError` when the andon is not open, `ValueError` for an empty key) that is folded into `notes` (same key: last write wins). CLI: `andon list --json` (`[]` when empty, same sort as the text output) and `andon note <id> --key <k> --value <v>`. `list_open()` now drops andons answered by an `<!-- andon-answer -->` comment and fetches each Issue's comments once; the andon comment format is unchanged.

- Base-branch health check (nexus #3664). `observe.main_health` (`MainHealthConfig(worktree, command, base_branch="main", timeout_seconds=1800)`) configures a command that `python3 -m issuesmith main-health` runs in a detached worktree of `origin/<base_branch>`; the result is written atomically to `<queue_state dir>/issuesmith-main-health.json` and the command is skipped while the SHA is unchanged. git / worktree / timeout failures raise `MainHealthError` (CLI exit 2) without touching the state. `observe()` reads the state (normal and `github_api_low` modes) and emits `MainRedEvent` / `MainGreenEvent`; policy halts `phase:develop` and raises one `broken` andon on red, and resumes on green. `HaltAction.keep_existing` keeps a halt raised by another event; `ResumeAction.event_kind` clears only a halt raised by that event (defaults keep the previous behaviour).

- `resume --from <step>` without `--handler` infers the handler from exec.jsonl (`_infer_handler_from_exec`: the `issuesmith:<handler>:<issue>` row whose `annotations.step_name` is the step) before falling back to the workflow YAML table, and prints `handler inferred from exec: <inferred> (table said <static>)` when they differ. When the handler has no run for an issue that exec.jsonl knows, it exits 1 with `no steps to reset: step <s> not found in handler <h> (try --handler …)` instead of letting `dag recover` reset 0 steps. Fixes `resume 3762 --from m1` resolving to `merge` while M1 / M2 run in the impl DAG (nexus #3844).

- `BaseFreshnessGate.fix()` no longer swallows a failed `git merge --ff-only`: on a diverged branch it rebases onto `origin/<base>`, and a conflicting rebase is aborted and raised (the violation stays blocking → andon instead of a silent loop). `run_requires_loop` bounds auto-fix rounds (`_MAX_AUTO_FIX_ROUNDS = 2`); remaining auto-fixable violations are waived after that (publish rebases at P3). `_run_pytest` gets a timeout (`ISSUESMITH_PYTEST_TIMEOUT_SEC`, default 1500 s) and returns 124 instead of hanging until the task timeout. Fixes P1 post-phase loops that hit the 3600 s task timeout while the base branch moved every few seconds (nexus #3865 / #3864).

- `steps/repair.py` asked the engine for role `implement`; the engine state only has `design` / `implementation`, so the requires repair loop (#3663) crashed with `KeyError` on its first real use and the step exited 1 without a message. Fixed to `implementation`; `tests/conventions/test_run_guarded_roles.py` rejects unknown literal roles.

- `publish` is idempotent after its own version bump: `_bump_commits_on_top` recognizes publish-made `chore: bump version to ...` commits at the top of `origin/<base>..HEAD`; the commit diff gate inspects the diff below them and `_maybe_bump_version` does not bump twice. `pr_list` failures (rate limit, network) return `PublishResult(status="PR_LIST_FAILED")` instead of a traceback. Re-running P3 after a failed PR lookup no longer fails with `P3_GATE_FAILED` on the bump commit.
- Derived allow_paths for newly failing tests (#3756). `TestsGate(allow_paths=...)` sets
  `derived_allow_paths` to test files under `tests/` that pass on base, fail on the branch and
  reference a changed file (path, module name, stem or public def/class in the diff);
  `run_requires_loop` keeps the union in `context["derived_allow_paths"]`, `PrScopeGate`
  (`derived_allow_paths=` / `GateBuildContext.derived_allow_paths`) allows them behind
  `check_derived_test_guard` (`derived_allow.test_weakened` / `derived_allow.test_skipped`),
  the repair instruction lists them, `run-guarded` prints a `derived_allow_paths:` block before
  `PIPELINE_STATUS:`, and CP2 accepts the files recorded in the P1 result. Disable with
  `derived_allow: {enabled: false}`
- GitHub API rate-limit brake (`api_brake:` in `issuesmith.yaml`, `ApiBreakConfig(enabled=False,
  min_remaining=800)`). `issuesmith.quota_gate` reads the latest `github_rate_limit` record that
  ghdag writes to `jobs/audit.jsonl`; while `remaining < min_remaining` and the reset time is
  still ahead, `dispatch_one` returns `github_api_low (remaining=…, reset=HH:MM)` before any
  forge call, and `observe()` runs a reduced, API-free mode (`dag_terminated` for in_flight
  Issues and `orphan_exec` only). `GitHubApiLowEvent` / `GitHubApiRecoveredEvent` are emitted
  once per state change (flag kept in quota-gate.json `resources.github_api_notified`) and map
  to notify-only andons (no halt). Disabled by default (#3769)
- `ScopeCouplingConfig.search_dirs`: configurable list of directories to grep for callers
  and tests (default `["tests", "src"]`). Set in `issuesmith.yaml` under `scope_coupling:
  search_dirs: [tests, src, workflows, tools, scripts]` to catch references in workflow
  templates, tool scripts, etc. (#3647)
- `scope_coupling._removal_names`: backtick identifiers and `` `${template_var}` `` names
  in removal-context table rows, removal section headings (heading text and body) are now unconditionally required search
  keys, allowing the gate to catch references to constants, YAML keys, and dataclass fields
  being removed (not just `def`/`class`-defined symbols) (#3647)

### Changed

- `observe()` cuts GitHub API calls: a per-tick `ObserveSnapshot` prefetches each in_flight /
  queued Issue once (`issue_get` with `labels`/`number`/`state`), and `_detect_dag_terminated` /
  `_detect_label_drift` read from it instead of fetching the same Issue again. All forge reads
  share one `max_api_calls` budget (one call reserved for the `develop-running` listing); when it
  is exhausted the remaining reads are skipped with a single WARN. No `/labels` or comments
  endpoints are called during observation. `ObserveConfig.max_api_calls` default 20 → 8.
  in_flight 3 with failed DAGs: 7 → 4 calls (#3768)

- `queue.dispatch_one` (tick) cuts GitHub API calls: Issue reads go through a tick-scoped
  cache (`_TickCachedForge`) so each Issue is fetched once per tick with the union of needed
  fields, and every `issues?state=open` list request (including the milestone
  `labels=scope:milestone` scan) shares one fetch filtered locally. `_find_untracked_running`
  consults DAG state first and skips the `develop-running` listing when no untracked DAG is
  running. Measured scenario (queue 1, in_flight 3, 17 stale running labels): 18 → 8 calls (#3759)

- `scope_coupling` gate now returns `scope_coupling.root_unavailable` (severity `fail`,
  `auto_fixable=False`) when the target repo clone is absent, instead of silently returning
  an empty violation list. This aligns with `scope_breadth.root_unavailable` (#3647)

- `andon.answer_if_open(client, andon_id, action)`: like `answer()` but silently skips
  when the andon is not found (already closed) and never calls `_call_resume_hook` (#3740)
- `andon list --all`: show all open andons in original unsorted order (new flag); default
  now sorts decision → broken → non-observe blocked → observe blocked (#3740)

### Changed

- `sync_observe_andons` now returns `tuple[set[str], set[str]]` = `(new_ids, resolved_ids)`
  instead of just `new_ids`; callers receive resolved IDs for auto-resolve (#3740)
- `dag_terminated` andon key is now `dag_terminated:{stripped_event_key}` (generation
  suffix stripped) so the same issue/phase/step deduplicates across generations (#3740)
- `observe/policy.execute()` auto-resolves `resolved_ids` andons by calling
  `answer_if_open`; `dag_terminated` andons are only auto-resolved when the issue is back
  in_flight (prevents premature resolution before user re-dispatches); deferred ids are kept
  via `QueueStore.retain_observe_andons` so a later re-dispatch still resolves them (#3740)


## 0.62.0 - 2026-09-25

### Added

- `run-guarded --requires-step <step>`: pre/post gate evaluation wraps the LLM call. Gates
  with `pre_llm=True` (`base_freshness`, `scope_breadth`) run before the LLM; the full
  `requires` list runs after via `run_requires_loop`. Non-repairable gate violations
  (`scope_breadth`) surface as `andon(decision)` with `widen:<files>`, `split`, `reject`
  options instead of triggering repair (#3663)
- `StepConfig.module` is now optional (empty string = LLM-only step). Dispatching a
  module-less step via `dispatch` raises `andon(broken)` immediately (#3663)
- `StepConfig.requires_declared`: `requires: []` in YAML is valid and means "explicitly no
  gates"; a missing `requires:` key in a non-repair step is a `validate_requires_chain`
  violation (#3663)
- `run_requires_loop` (renamed from `_check_requires_loop`): fetches a fresh issue body on
  every evaluation and rebuilds gates from scratch to avoid staleness (#3663)
- `changed_files(worktree_path, base_branch)`: returns sorted union of committed and
  uncommitted changes vs `origin/<base>`, excluding `jobs/`, `logs/`, `.pipeline-state/`
  (#3663)
- `PrScopeGate.check()` returns one `Violation(rule_id="pr_scope.out_of_allow")` per
  out-of-scope file; `fix_hint` follows `widen:<file>` pattern (#3663)
- `LintGate` and `ExternalLeakGate` now target `changed_files()` instead of `allow_paths`
  globs, eliminating false positives when globs over-match (#3663)
- `andon.answer("widen:<files>")`: updates `allow_paths` in the issue body YAML block and
  calls `resume(issue_num, from_step=step)` automatically; posts a comment only when no
  YAML block is present (#3663)

## 0.61.2 - 2026-09-25

### Added

- `resume <issue> --from <step> --force`: re-run the step and everything downstream even if
  they already succeeded (done markers and results are cleared). Until now re-running a
  succeeded step meant moving `jobs/done/<uuid>` aside by hand (twice on 2026-09-25, #3628)

### Fixed

- `resume --from` no longer deletes the result files of succeeded downstream steps that
  recover will not re-run (0.59.1 cleared every downstream result; a `--from` on a succeeded
  step would have left later steps without their inputs)

## 0.61.1 - 2026-09-25

### Fixed

- `publish`: the remote branch is fetched with an explicit refspec
  (`+refs/heads/<branch>:refs/remotes/origin/<branch>`). In the single-branch clones used for
  external repositories (`fetch = +refs/heads/main:refs/remotes/origin/main`) a bare
  `git fetch origin <branch>` never created `origin/<branch>`, so every publish after the
  first took the "new branch" path and was rejected non-fast-forward instead of using
  `--force-with-lease` (sumipan/nexus#3628 generation 3)

## 0.59.1 - 2026-09-24

### Fixed

- `resume --from <step>` restores what the restarted DAG needs instead of leaving it to the
  operator: the result files of the re-run steps are cleared first (ghdag keeps a non-empty
  result and discards the rerun's stdout, sumipan/nexus#3638), and after `dag recover` the
  `<phase>-running` label comes back (`<phase>-ready` removed) and the issue is registered in
  in_flight. Without this the P3 finalizer failed with "REPORT_DONE requires
  issuesmith:develop-running" on every recovery after #3662 released the slot
  (sumipan/nexus#3627 / #3696, 2026-09-24)

## [Unreleased]

### Changed

- `TestsGate` now runs all tests without `-x`, compares failures against `origin/<base_branch>`,
  and marks preexisting failures non-blocking (AC-6 / #3494 sub-2 AC-6). Added baseline comparison
  via temporary git worktree, fail-safe for collection errors (rc=2), and correct handling of
  parametrized test IDs with spaces (sumipan/nexus#3646)

### Removed

- `gate_rules.PREFLIGHT_PARITY`, `gate_rules.STOP_STATUS_SUFFIXES`,
  `gate_rules.assert_preflight_parity`, and the `StepResult.__post_init__` stop-status guard
  were all provisional scaffolding from #3487 / issuesmith#61. Stop-status quality is now
  guaranteed structurally by the requires-chain validation introduced in sumipan/nexus#3626 /
  #3627; the one-off parity table is no longer needed (sumipan/nexus#3628).
- `test_workflow_conventions.py` R3 tests (`test_r3_*`) removed alongside the code they
  guarded; R1 (contract-parser uniqueness) test is unchanged.
- `ScopeCouplingConfig.ignore_symbols` (31-word exclusion list) and its YAML parser removed;
  configs that still carry the `scope_coupling.ignore_symbols` key now raise `ConfigError` so
  operators remove the dead setting. The requires-chain validation introduced in
  sumipan/nexus#3626 / #3627 makes per-symbol exclusions structurally unnecessary
  (sumipan/nexus#3628).

### Added

- `branch_reuse.is_base_recorded(repo_dir, branch)`: public helper that returns True if
  `git config branch.<branch>.issuesmithbase` is set; used by both context_hook and P0 to
  avoid duplicating the lookup (sumipan/nexus#3695)
- `build_context` now returns a `reuse_source` key (`"comment"` / `"recorded"` /
  `"unrecorded"` / `"none"`) indicating how the pipeline_id was determined (sumipan/nexus#3695)
- P0 posts an Issue comment and prints `WORKTREE_REUSED: <branch>` to stdout when the
  target branch already existed before preparation (sumipan/nexus#3695)
- `issuesmith resume --from <step> --mark-done <step>`: explicitly mark a failed/cancelled/skipped
  ancestor step as succeeded before recovering, so `--from` can restart from a later step without
  re-running the already-completed work; `--mark-done` may be repeated for multiple ancestors
  (sumipan/nexus#3636)

### Fixed

- `_fetch_issue_comments_from_api` now calls `get_issue_comments` (full pagination, ghdag
  v0.72.0) instead of `issue_get(fields=["comments"])` which returned only the first 30;
  falls back to the old path if `get_issue_comments` raises (sumipan/nexus#3695)
- `find_reusable_branch` now accepts branches without `issuesmithbase` recorded (pre-0.56.0
  era) as long as they share common history with base, are not merged, and have at least one
  commit ahead; orphan/unrelated branches are still excluded (sumipan/nexus#3695)
- ghdag dependency bumped to `v0.72.0` (fixes full-pagination for comments and issues)
- `issuesmith resume --from <step>` now checks for upstream failures before calling
  `ghdag dag recover`; if an ancestor step is failed/cancelled/skipped/dep_failed, the command
  exits 1 with a message showing the blocking steps and two recovery options, instead of silently
  reporting success while no step actually restarts (sumipan/nexus#3636)

## 0.58.0 - 2026-09-24

### Added

- `observe.dag_state.load_dag_states`: reads DAG liveness from `exec.jsonl`, done markers, and
  `running/<uuid>.json` markers without any GitHub API calls; returns `DagState` per issue
- `observe.events.DagTerminatedEvent`: fired when an issue's DAG is `failed` and the issue is
  still tracked in `in_flight` or has a `develop-running` label
- `observe.policy.ReleaseInFlightAction`: removes the issue from `in_flight` and removes the
  `<phase>-running` label without adding a `<phase>-ready` label (preventing auto-redispatch)
- `observe._detect_dag_terminated`: detects failed DAGs and emits `DagTerminatedEvent`

### Fixed

- `_find_untracked_running` now only re-registers issues whose DAG is actually running (has a
  `running/<uuid>.json` marker); issues whose DAG has failed are excluded so they are not
  re-added to `in_flight` on every tick (sumipan/nexus#3662 bugfix 1)
- `_dispatch_pipeline_ready` no longer blocks for issues whose DAG is still running even when
  those issues are absent from `in_flight` (e.g. merged and auto-closed by GitHub before the
  DAG finished); only truly orphaned / pending exec rows continue to block (sumipan/nexus#3662
  bugfix 2)
- `_detect_orphan_exec` skips exec rows whose issue's DAG is still running, eliminating false
  orphan andons for CLOSED issues mid-execution (sumipan/nexus#3662)

## 0.57.2 - 2026-09-24

### Fixed

- `config.load_config` no longer imports the gate registry to validate `requires`. The registry
  imports every gate rule, some of which call `get_config()` at import time, so any
  `issuesmith.yaml` with `requires:` crashed every command with
  `ImportError: partially initialized module 'issuesmith.gates'` (sumipan/nexus#3687, found
  while resuming #3627). Gate ids and input_kind compatibility are now validated by
  `gates.validate_step_requires`, called by `doctor` (`requires_chain`), `dispatch` (fail fast,
  exit 2) and `config show`; the messages are unchanged
- `tests/conventions/test_config_load_is_import_light.py` loads a config that declares every
  registered gate in a fresh interpreter, and asserts the loader never imports `issuesmith.gates`

## 0.57.1 - 2026-09-24

### Fixed

- `publish`: a failing plain `git push` no longer escapes as a bare `CalledProcessError` (the P3
  step crashed with only a traceback while the commit was already complete, sumipan/nexus#3680).
  Pushes are retried twice on transient errors (network, auth) and then reported as
  `PUBLISH_STATUS: PUSH_FAILED` with git's stderr; rejections keep `PUSH_DIVERGED` without retry

## Unreleased

### Added

- `gates.GATE_REGISTRY`: unified registry now includes all `gate_rules/` ids (auto-imported from
  ghdag's `GATE_REGISTRY`), worktree gates (`lint`, `tests`, `external_leak`, `base_freshness`),
  and issue adapters (`deps`, `scope`, `pr_scope`). Every entry has a `build(GateBuildContext)`
  factory; the 4 hand-written tables (`_KNOWN_GATE_INPUT_KINDS`, `WORKTREE_GATE_IDS`,
  `dispatch._build_worktree_gate`, ghdag direct-lookup) are replaced by this single source.
- `gates.GateBuildContext`, `gates.GateBuildError`, `gates.GateEntry.build`: new public types.
- `gates.dep.DepsGate`, `gates.scope.ScopeGate`, `gates.pr_scope.PrScopeGate`:
  `RequiresGate` adapters wrapping existing check functions.
- `steps.repair`: new module. `run(ctx, step)` executes one LLM repair cycle via `run_guarded`,
  reads `ctx.repair_violations` / `ctx.repair_step_origin`, and guards against re-entry via
  `ISSUESMITH_REPAIR_ACTIVE`.
- `steps.base.StepContext`: `repair_violations` and `repair_step_origin` fields (default `""`).
- `ops.dispatch`: `_context_to_step` now passes `repair_violations` / `repair_step_origin` to
  `StepContext`. `_build_requires_gates` uses `GATE_REGISTRY.build()` instead of hand-written
  tables; `GateBuildError` → andon(broken). Repair step (`repair`) skips requires re-evaluation.
  `ISSUESMITH_REPAIR_ACTIVE` guard prevents re-entry from bash templates.
- `ops.doctor.validate_requires_chain`: also checks that requires ids are in `GATE_REGISTRY`;
  `repair` step is exempt from the "must have requires" rule.
- `ops.preflight.main`: runs `_check_requires_chain` and prints `requires_chain: ok / FAIL`.
- `README.md`: new `## Gates` table listing all 15 registered gate ids and their source.
- `tests/conventions/test_gate_registry_complete.py`: structural completeness tests for the gate
  registry (ghdag ids, worktree classes, README table parity).
- `tests/steps/test_repair.py`: unit tests for `steps.repair.run`.

### Changed

- `config._build_steps`: `_KNOWN_GATE_INPUT_KINDS` removed; gate validation now consults
  `GATE_REGISTRY`. Input_kind rule relaxed: issue gates can be used in worktree steps
  (body + labels are always available). Worktree gates remain worktree-only. Error message now
  says `missing gate ids` instead of `unknown gate ids`.
- `gates.worktree`: `WORKTREE_GATE_IDS` (frozenset) replaced by `WORKTREE_GATES` (dict of
  build factories).

- `branch_reuse`: new module with `find_reusable_branch`, `record_base`, and `previous_commits`.
  `find_reusable_branch` scans local branches for a previous-generation branch of the same Issue
  that has uncommitted work and a matching `issuesmithbase` config entry, enabling `context_hook`
  to reuse the same `pipeline_id` across `redispatch`/`resume` generations so P0 reconnects to
  the existing worktree instead of creating a new one.
- `context_hook.build_context`: new `previous_commits` key in the returned context dict.
  Populated with `<sha7> <subject>` lines when the `pipeline_id` was restored via branch reuse;
  empty string for comment-restored and new-uuid cases.

### Changed

- `context_hook.build_context`: `pipeline_id` determination now has a second fallback (between
  comment-restore and new-uuid): `branch_reuse.find_reusable_branch` searches the target clone
  for a local branch matching `feat/issue-N-[a-f0-9]+` with `issuesmithbase == base_branch`,
  not merged into base, and with at least one commit ahead. `target_repo` / `target_clone_path`
  resolution is moved before `pipeline_id` determination so the search uses the correct repo dir.
- `steps.p0_worktree._prepare_local` / `_prepare_cross_repo`: call
  `branch_reuse.record_base(repo_dir, branch, base)` after `prepare_worktree` succeeds (new
  creation, existing branch attach, and existing worktree reuse). Idempotent; host companion branches are
  not recorded (they are not candidates for reuse).

## 0.55.1 - 2026-09-23

### Fixed

- `dispatch`: the `QuotaGate` used to register a deferred task now gets `brake_state_path`
  (`paths.brake_state`). Without it `release_ready` saw every engine as available and re-queued
  a brake-paused task on the next tick, so the step ran, deferred, and ran again (sumipan/nexus#3627
  cp2 launched twice within four minutes while all engines were brake-paused)

## 0.53.1 - 2026-09-23

### Fixed

- `observe.policy.execute` raises each andon **once per occurrence** instead of re-emitting it to
  the sinks on every tick (a halted milestone produced a Slack post every 30 minutes,
  sumipan/nexus#3621). `QueueStore.sync_observe_andons` remembers the ids whose condition is
  still present; an id is forgotten when the condition clears, so a recurrence is reported once
  more. `AndonAction.key` gives the condition a stable identity (`stall:<phase>`,
  `orphan:<uuid>`, `chain_halted`, `timeout:<uuid>`, `systemic:<step>:<class>`,
  `forge_unavailable`, `skew:<package>`) independent of counters in the summary
- `execute(..., client=)` makes the andon canonical for Issue-bound actions (Issue comment +
  attention label through `raise_andon`, sinks included); `observe --apply` passes the forge
  client. Calls without `client` keep the sink-only behaviour

## 0.53.0 - 2026-09-23

### Added

- CI runs `mypy src/issuesmith/` and `pytest --cov=issuesmith --cov-fail-under=72`
  (OSS_QUALITY chapter 8 section 8.5, sumipan/nexus#3574). `[tool.mypy]` (python 3.10,
  `warn_unused_ignores`, missing imports ignored only for ghdag / yaml) and `[tool.coverage.run]`
  in `pyproject.toml`; `pytest-cov` and `mypy` in the `dev` extra
- `src/issuesmith/py.typed` (PEP 561), shipped through `[tool.setuptools.package-data]`

### Changed

- Coverage floor is 72: measured 72.2% on 2026-09-23 (9922 statements, 2757 missed, full suite),
  above the 70 floor ghdag uses, so the measured value is the one that must not drop
- mypy baseline: 35 errors on 33 lines silenced with `# type: ignore[<code>]  # TODO(#3611)`
  (12 `ForgePort.api_request` attr-defined, 3 `Template.get_identifiers`, 14 Optional handling,
  1 `FailureClass` call-arg, 1 no-redef); 10 stale `type: ignore` comments removed. The dead
  `ops.label_hygiene` import in `cli.py` is silenced by a `[tool.mypy.overrides]` block tagged
  `TODO(#3612)` because its error code depends on the environment.
  Reducing the backlog is tracked in sumipan/nexus#3611
- CI installs ghdag from the pyproject pin instead of a hardcoded `v0.52.0`
## 0.52.1 - 2026-09-23

### Added

- `tests/conventions/`: structural tests (OSS_QUALITY chapter 8, sumipan/nexus#3571). CLI table vs
  usage / docs / deprecation advice, lazily imported handler modules, `__all__` resolution with a
  shrinking list of private cross-module imports, no host workflow vocabulary in verbs / gates /
  observe / andon / labels / dispatch / engine, every ghdag name used exists in the pinned ghdag, and
  write / read-back round trips on `LocalForge` (andon raise / list / answer, label apply,
  `MERGE_DONE` projection vs `labels.project`, queue enqueue / in-flight / complete). Each
  detector has a reproduction test for the incident it guards against (#3566, #3515, #3507)
- `doctor` prints `upstream_apis: ok` / `upstream_apis: missing: ...` from
  `ops.preflight.REQUIRED_UPSTREAM_APIS` (ghdag names reached at runtime through getattr)

### Known violations (strict xfail, remove the entry when fixed)

- `cli.py` `labels` handler imports the removed `issuesmith.ops.label_hygiene` (sumipan/nexus#3612)

## 0.52.0 - 2026-09-23

### Changed

- `dispatch`: a `RetrySignal` now registers the running task with `QuotaGate.defer` (uuid from
  `GHDAG_TASK_UUID`, role engines from `ROLE_ENGINES`) and prints `PIPELINE_STATUS: DEFERRED`,
  so ghdag marks the task `DONE_DEFERRED` and `release_ready` re-queues it once an engine is
  available again (sumipan/nexus#3515). Previously the task exited 0 with no status and stayed
  waiting until a manual `resume`
- ghdag pin raised to `v0.68.0` (exports `GHDAG_TASK_UUID` to launched tasks)

## 0.51.0 - 2026-09-22

### Changed

- `gate_rules.scope_coupling` requires follow-up only for callers / tests of public symbols
  defined in the files the Issue changes and for basenames of deleted or moved files
  (declaration-derived keys). Basenames of `allow_paths` entries and identifiers defined elsewhere
  are reported for reference in `fix_hint` and never widen `allow_paths`, so the requirement no
  longer grows with `allow_paths`. When widening would exceed `scope_breadth.max_files`, the
  message says so (sumipan/nexus#3527).
- Issue YAML `scope_mode: internal` declares an unchanged public interface; `scope_coupling`
  returns no violations for it (sumipan/nexus#3527).

## 0.50.4 - 2026-09-22

### Fixed

- `observe`: `orphan_exec` reads the issue number from the third segment of the idempotency key,
  so generation-suffixed keys (`issuesmith:impl:3548:1`) no longer report issue `#1`
  (sumipan/nexus#3523).

## 0.50.3 - 2026-09-22

### Fixed

- `ops.labels.project`: the `queued` marker is additive. A queued issue keeps its phase label
  (for example `draft-done`, which `queue._phase_preconditions` requires before `develop`), so
  `labels reconcile --fix` no longer strips a label that dispatch depends on (sumipan/nexus#3601).

## 0.50.2 - 2026-09-22

### Fixed

- `observe --json` no longer raises `TypeError: Object of type frozenset is not JSON serializable`:
  `LabelDriftEvent.add` / `.remove` are sorted tuples and the CLI passes a JSON default for sets
  (sumipan/nexus#3590).
- `resume --from <step>` accepts `--workflow` (default: stem of `paths.workflow`, e.g. `issuesmith`)
  and `--handler`, and forwards `--workflow` to `ghdag dag recover`. Hosts with several workflow
  files previously got `multiple workflows found ... specify --workflow` on every call
  (sumipan/nexus#3590).

## 0.50.1 - 2026-09-22

### Added

- `tests/conftest.py`: session-scoped autouse `_no_side_effects` fixture that guards against
  filesystem writes outside pytest's tmp directory. The fixture redirects module-level path
  constants (`QUOTA_STATE_PATH`, `BRAKE_STATE_PATH`, `EXEC_PATH`, `DONE_DIR`, `JOBS_DIR`,
  `DEFAULT_TRIAGE_LOG_PATH`) to `basetemp` and sets `ISSUESMITH_QUEUE_DIR` so `dispatch_one`
  and triage writes stay within the test sandbox. Any write outside `basetemp` raises
  `AssertionError("side effect outside tmp: <path>")`. A session finalizer asserts that
  `jobs/`, `logs/`, and `.pipeline-state/` do not exist at the repo root after the suite.
- `tests/test_no_side_effects.py`: smoke tests verifying the write-guard harness (AC-1) and
  that no runtime directories appear at repo root (AC-2).

## 0.48.1 - 2026-09-22

### Added

- `scope_coupling.enabled` (default `true`): set `false` in `issuesmith.yaml` to turn the
  CP1/B1 scope coupling gate off. The gate demands every caller of a core module and
  contradicts `scope_breadth` (nexus #3431 / #3504 / #3522); it stays off until redesigned
  in nexus #3527.

## 0.43.1 - 2026-09-21

### Fixed

- `steps.cp2_checkpoint`: `success_statuses` no longer lists `CP2_SKIPPED`. Since 0.43.0 (#3505)
  `engine.run_guarded` raises `ValueError` for `*_SKIPPED` success markers, so every CP2 failed in
  its deterministic prefix before the review started and raised an empty `decision` andon
  (sumipan/nexus#3506, 2026-09-21). `CP2_SKIPPED` now falls through to `CP2_FAILED` (R2).
- `steps.cp2_checkpoint.run` re-raises `engine.RetrySignal` so a paused engine is deferred by
  `ops.dispatch` instead of being reported as a review failure; other exceptions print a
  `REASON:` line before `CP2_FAILED`.

## 0.42.0 - 2026-09-21

### Changed

- `engine._execute` no longer sleeps up to `ISSUESMITH_ENGINE_WAIT_MAX_SEC` while every allowed engine is
  paused; it raises `RetrySignal(reason=QUOTA_PAUSED, after=resume_at)` immediately and `ops.dispatch`
  registers a ghdag `QuotaGate` defer and applies the `<namespace>:waiting` label (exit 0, no
  `DEP_FAILED`). Merged as PR #63 for sumipan/nexus#3485 without a version bump, so v0.41.0 did not
  include it; this release exists to publish it.

### Added

- `issuesmith.contract`: single canonical parser for the change table (bold label and heading forms)
  used by the B1 gate, milestone helpers and SUB1 alike; `CONTRACT_EXTRACTORS` names the functions
  that may only be defined there (#3487)
- `gate_rules.PREFLIGHT_PARITY` + `tests/test_workflow_conventions.py`: deterministic detector for
  the workflow design conventions (R1 one parser per contract section, R3 every runtime stop status
  has a preflight rule or an explicit runtime-only reason) (#3487)
- `b1_milestone_subdesign.change_paths_unreadable`: B1 fails when a sub design's change table yields
  no path for its repo — the exact condition under which SUB1 cannot build a child (#3487)
- `scope_breadth.root_unavailable`: CP1 fails closed when the cross-repo clone is missing (#3487)
- `tests/contract/`: fixture parity tests feeding the same body to gate and step (#3487)
- `steps.scope_gate.resolve_scope_root`: single root resolver shared by CP1 (`gate_rules.scope_breadth`),
  `gate-preflight`, and P0 (`steps.p0_worktree`) — replaces the private `_resolve_root` copy that
  diverged from what P0 measured (#3487)
- CP1 / `b1_verify` narrow oversized `allow_paths` deterministically to the union of the change table
  and the AC `paths_must_exist` list and continue, instead of failing, when the narrower set is itself
  within threshold; the rewritten allow_paths are persisted to the Issue body and a comment records the
  before/after (#3487)
- `scope_gate.record_p0_trip_metric` + P0 comment wording: a P0 trip after CP1 passed is flagged as a
  gate contradiction (workflow defect) and recorded as `scope_gate.p0_trip` in `jobs/metrics.jsonl` (#3487)

### Fixed

- SUB1 never inherits the parent's `allow_paths`; a row whose change table is unreadable fails
  instead of creating a child with the parent's `tests/**` (nexus #3483 tripped P0 with 91 files) (#3487)
- `scope_breadth` measured `.claude/external/<owner>/<repo>` (never exists) and passed silently;
  now uses `paths.external_dir/<repo>`, the layout `context_hook` actually clones into (#3487)

- `tests/test_no_cjk.py`: CI gate enforcing zero CJK characters in the fully-migrated test files
  (`steps/test_m1_merge.py`, `test_body_editor_shim.py`, `gate_rules/test_cp1_gate.py`) (#3385)
- `tests/gate_rules/test_cp1_gate.py`: ASCII-only duplicate of core CP1 gate tests, no Japanese
  fixture data (#3385)

### Changed

- `tests/steps/test_m1_merge.py`: Replace Japanese PR/issue titles in live-capture fixtures
  with English equivalents (#3385)
- `tests/test_body_editor_shim.py`: Replace Japanese section names with English in all assertions
  (#3385)
- `tests/test_body_editor_normalize.py`: Inject English config in `relocate_sub_plan` tests;
  replace hardcoded Japanese section names with config-driven English names (#3385)

### Fixed

- `steps.sub1_create._run_guarded_body`: `resolve("implementation", "default")` raised ValueError
  because the tier is outside TIERS (light / heavy), so the LLM body generation for child Issues was always
  skipped and children were created as bare templates (empty design, AC "(from parent)"). No tier is passed
  now (the model in the state is used as is) (nexus #3379 / #3322)
- `steps.sub1_create._resolve_dependencies`: sequential dependency references were replaced by substring,
  so for `#2, #3`, after the `#3382` replacement `#3` matched inside `#3382` and became `#3383382`, and child
  Issue validation (V4) halted the chain. Replacement is now a token-level regex, and the exclusion of
  milestone references goes through the same path (nexus #3379 / #3301)

### Fixed

- `ac_contract.run_checks`: accept the plain string form of `references_must_resolve` (`- docs/FOO.md`)
  as a "file exists" check, and treat a dict without `key_path` the same way.
  Previously M2 failed with `TypeError: string indices must be integers` (nexus #3290)
- `steps.m2_finalize._evaluate_dual_root`: exceptions during contract execution are fail-open (stderr log +
  return the basic verdict), so a contract format variation no longer crashes the whole impl step (nexus #3290)

### Added

- P0 **scope_gate** (`steps.scope_gate` / `config.ScopeGateConfig`): after the worktree is created,
  count the tracked files and lines matching `allow_paths`; above the default thresholds (80 files / 20000 lines),
  stop P1 with an Issue comment + `issuesmith:scope-too-large` + `SCOPE_TOO_LARGE`.
  Issue YAML `scope_gate.max_files` overrides the limit per Issue (`hard_max_files` is validated by CP1) (#3349)
- `paths.brake_state`: add the issuesmith budget gate (falls back to `quota_state` by default);
  the queue / engine pause decision is the union of the global quota gate and the budget gate.
  `call_managed` and `rate_limit_detected` always write to `quota_state` (#3263)
- `pr_diff_scope` gate (`issuesmith.pr_scope.check_pr_diff_scope`): at the start of CP2,
  check the PR's changed files against `allow_paths` / `forbidden_pr_paths` (`jobs/**`, `*.jsonl`, etc.);
  on a violation, comment and stop M1/M2 with `CP2_FAILED`. P0 checks for a dirty `jobs/`
  after the worktree is created (#3178)
- `gate_rules.milestone_consistency`: detect a mismatch between a split-plan pattern in the body (the
  split-plan heading, a localized sub heading, or `#### Sub N:`) and the `scope:milestone` label.
  Wired into CP1 `check_gate()` and B1 Verify so such an Issue does not take the develop fast path by mistake (#3077)
- `body_editor.normalize_sub_headers` / `relocate_sub_plan`: deterministic normalization of English sub
  headings, and of a split plan under the design section, which is moved to the milestone section (#3077)
- `issuesmith convert-to-milestone <N>`: recover an Issue wrongly sent to develop onto the milestone path
  with one command (DAG cancel, labels, milestone object, in_flight removal,
  draft redispatch). Supports `--dry-run` (#3077)
- `redispatch --phase sub`: re-run the sub phase of the milestone path. `cmd_redispatch`
  removes a stale `in_flight` entry first (#3077)
- `gate_rules.cp1.check_test_version_exact_assert`: detect exact-match asserts in tests/ on `version == "X.Y"` /
  `git+https://…@vX.Y` from the unified diff (#3065)
- Milestone chain multi-repo validation: V1 expects child `target_repo` from the parent
  split-plan target-repository column (falls back to parent `target_repo` when the column
  is absent); unsupported repos fail V1; V2 `allow_paths` checks only change-table rows
  for the child's `target_repo` (#2961)
- `issuesmith milestone status` shows each child's `target_repo`

### Fixed

- engine: when every engine is paused with `resume_at=None` (budget brake, etc.), no longer sleep for
  30 to 60 minutes in one go; re-read `QuotaGate.snapshot()` every `ISSUESMITH_ENGINE_WAIT_POLL_SEC`
  (default 60 s). Waiting plus LLM execution stays within `ISSUESMITH_TIMEOUT_SEC`,
  and the expected wait is not added to the `call_managed` timeout. Fixes the 2026-09-13 nexus #3252
  CP2 case, where the pause was not rechecked long after codex resumed, ending in `DAG_TASK_TIMEOUT` and a double run (#3256)
- publish: so that the re-push after a rebase is not rejected as non-fast-forward, when the remote tip is
  not an ancestor of `HEAD` the branch is updated with `git push --force-with-lease=<branch>:<remote_sha>`.
  A lease failure (e.g. unknown commits by someone else) returns `PUBLISH_STATUS: PUSH_DIVERGED`.
  Before pushing it runs `fetch` and prints the `rev-list` ahead/behind counts to stdout (#3237)
- publish: before rebasing, `_ensure_rebased` discards uncommitted changes under `RUNTIME_DIR_EXCLUDES`
  (`jobs/**`, `chat/**`, `sessions/**`, `logs/**`). If dirt remains inside allow_paths
  it returns `PUBLISH_STATUS: DIRTY_WORKTREE`; a real conflict returns
  `REBASE_CONFLICT` (with the list of conflicting files, after `--abort`). Prevents every P3 from ending in
  `REBASE_CONFLICT` because of dirty runtime files in host worktrees (#3227)
- publish: the diff in `_check_commit_diff_gates` changes from two-dot (`origin/<base>..HEAD`) to
  three-dot (`origin/<base>...HEAD`, from the merge base). Prevents the false positive where a base that
  merely advanced showed a reversed `version =` diff and failed with `P3_GATE_FAILED`. Before publishing it runs
  `git fetch` and, when needed, `rebase`; a conflict returns `PUBLISH_STATUS: REBASE_CONFLICT` (#3221)
- M1: when the PR merge succeeds and only `post_merge_test` fails, apply `issuesmith:merge-running`
  so the M1r → M2 label transition is not lost (#3221)
- M2 finalizer: `merge-done` is reachable from `develop-done` / `merge-ready` / `merge-running`, and
  when `transition()` fails because the phase label is missing, a fallback replaces the label directly with `issue_update` (#3221)
- queue: the paused check uses the role of each phase, so `develop` / `merge` / `sub` of the
  implementation role can be dispatched while the design engine (claude) is paused.
  CP2 (design) sleeps and retries at a fixed interval even with `resume_at=null`,
  delaying REJECT up to 6h by default. The wait is also added to the `call_managed` timeout (#3091)
- queue: the design slot release right after `draft-done` relied on labels alone, so an
  Issue with unfinished brushup/impl exec rows dropped out of `in_flight`, the impl DAG
  started by the watcher became untracked, and `_dispatch_pipeline_ready` stopped the
  whole queue. The slot is not released while unfinished exec rows exist, and an Issue that is
  `develop-running` but missing from `in_flight` is re-registered on tick. `queue status` /
  `queue doctor` show Issues running untracked (#3092)
- publish runs `check_version_line_in_diff` and `check_test_version_exact_assert` after the commit and
  before the version bump, and stops with `P3_GATE_FAILED` on an LLM change to the `pyproject.toml`
  `version =` line or on exact-match version / pin asserts in tests/ (#3065)
- Update the ghdag dependency version in `pyproject.toml` from v0.35.0 to v0.44.0 (`[ghdag]` / `[dev]` extras)
- Update the version shown in `README.md` and its install steps from v0.1.0 → v0.10.0, and add the reference version and check date at the top
- Fix the error text in `src/issuesmith/github_api.py` from the old dotted form (`issuesmith.queue enqueue`) to the unified CLI form (`issuesmith queue enqueue`)
- `engine check` checks every entry of `DEFAULT_LIGHT_MODELS` (`engines.<role>.light_model.<engine>` in `issuesmith.yaml`) against the allowlist and, on a miss, names the key to fix. `engine resolve --tier light` adds `allowlist_valid` / `reason`. On the `--engine` override path, a light model outside the allowlist also falls back to heavy (nexus #2981)
- `_iter_issuesmith_exec_records` misread the last element of a generation-suffixed idempotency key (`issuesmith:impl:2959:1`, added by ghdag on redispatch) as the issue number, treated the DAG being redispatched as an "orphan" outside in_flight, and stopped every dispatch with `pipeline not idle`. `issuesmith:<handler>:<issue>[:<generation>]` is now parsed correctly (2026-09-09, observed on the redispatch of nexus #2959)

### Changed

- Milestone chain: when all children are `CLOSED` with `issuesmith:merge-done`, auto-close the parent (config `milestone_chain.auto_close_parent`, default `true`). Children closed without merge-done halt the chain for human review (#2959)

## 0.8.2 - 2026-09-09

### Fixed

- When the queue applies `*-ready` and the handler's idempotency key is already consumed, it starts the run with `ghdag trigger --redispatch`, raising the generation
  (previously the watcher kept skipping with "already dispatched" after `redispatch` / `enqueue --force`)
- The standalone-line check for `PIPELINE_STATUS` tolerates backtick / bold decoration (codex printed it decorated and a CP2 PASS was treated as FAIL)

## 0.8.1 - 2026-09-09

### Fixed

- `engine resolve --tier light` falls back to the heavy model instead of stopping the pipeline with
  `EngineModelError` when the light model is not in the `configs/llm-models.yml` allowlist (prevents a recurrence of #2968 / #2986)
- `engine check` also checks the config default light model against the allowlist when the state is unset
- codex default light model: `gpt-5.4-mini` → `gpt-5.5` (the former returns 400 under ChatGPT account auth)

### Added

- Queue allow_paths conflict gate, `concurrency.strict_order`, draft-done in_flight release, and role-aware in_flight accounting (#2980)
- `sub` queue phase with `issuesmith:sub-ready` / `sub-running` / `sub-done` labels
- Milestone chain automation (`milestone_chain` config, `advance_milestone_chains`, `milestone status` / `milestone resume` CLI)
- Public `get_dep_status` / `is_satisfied` APIs in `dep_extractor`

## 0.1.0 — 2026-09-05

### Added

- Initial release of `issuesmith` as a standalone package extracted from a host repository
- Unified CLI: `python3 -m issuesmith <command>` / `issuesmith` console script
- Core modules: context hook, gates (cp1/m2/b1), queue/triage, engine, ops (dispatch/publish/doctor/smoke/version-bump)
- Configuration via `issuesmith.yaml` (env `ISSUESMITH_CONFIG`, cwd walk-up, package-root fallback, builtin defaults)
- Depends on ghdag `v0.35.0` (optional `[ghdag]` / `[dev]` extras)
