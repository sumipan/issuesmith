# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## Unreleased

- `ISSUESMITH_QUEUE_DIR`, `METRICS_JSONL_PATH`, and `AGENT_SKILLS_DIR` are no longer read; setting any of them raises `ConfigError`. Move queue paths to `paths.queue`, `paths.queue_state`, and `paths.queue_lock`, metrics to `paths.metrics`, and the skills directory checked by `doctor` to the new `paths.agent_skills` (`~/.agents/skills` by default). `QueueStore` no longer uses a per-test directory under pytest when `ISSUESMITH_QUEUE_DIR` was set.
- Andon widen, lane views, milestone chain ticks, observer issue reads, and precondition PR lookups log a WARNING with the issue or PR number and the exception when a forge read, comment post, or resume fails, instead of skipping silently.
- Queue and dispatch log a WARNING (or DEBUG for best-effort metrics) with the issue number and the exception when `issue_get`, a comment post, gate lookup, or metrics write fails, instead of skipping silently.
- Fallback exception handlers now log instead of failing silently: WARNING in `gates.command._baseline_ref`, `gates.worktree._baseline_ref`, `ops.labels.reconcile` (open-issue listing per andon label), `ops.publish._ensure_rebased` (conflicting commits), `ops.redo_check.run_check` (issue `allow_paths` metadata), and `repair.apply_auto_fixes` (gate `fix`); DEBUG in `scope_gate.record_p0_trip_metric`.
- Import `parse_frontmatter_fields`, `validate_frontmatter`, and the milestone gate helpers (`SUB_HEADER_RE`, `change_paths_for_repo`, `extract_change_table_rows`, `first_section`, `iter_sub_blocks`, `normalize_path`, `parse_table_rows`, `plan_dep_refs`, `table_cell_spans`) from `issuesmith.contract`, not from `issuesmith.queue_triage` or `issuesmith.gate_rules.milestone_subdesign_rules`. The `ac_contract.REPO_ROOT` module constant was removed; use `get_config().root` or pass `repo_root` to `contract_failures`.
- The GitHub API rate-limit brake (`api_brake`) never engaged before, because `read_github_api_state` matched the key `event` while ghdag writes `event_type`. It now reads the newest record; when the remaining budget is below `min_remaining`, the queue does not start new work until the reset time.
- JSONL readers across resume, recovery, queue, diagnose, quota gate, metrics, and convert-to-milestone now log one WARNING per file read (path and skipped-line count) when a line fails to parse, using `issuesmith.observe.jsonl.parse_jsonl_lines` or the same message shape in the quota-gate reverse audit scan.
- The observer now logs one WARNING per JSONL file read, naming the file path and the number of lines that failed to parse, instead of skipping those lines silently (`issuesmith.observe.jsonl.parse_jsonl_lines`).
- New `issuesmith resume <issue> --rebuild` (`issuesmith.resume.rebuild_from_p0`) deletes the issue's branch on `origin` when it exists, removes the worktree and the local branch, and resumes from the prepare step with `--force`; nothing changes when the remote branch cannot be read. The refusal line for a changed design now names this command, and andons on an Issue whose recorded design no longer matches offer only the new `design_changed` action (never answered by agents), which runs the rebuild.
- `prepare` records a fingerprint of the Design and Acceptance Criteria sections when it creates a worktree (`issuesmith-design.json` in the worktree's git directory), and `resume` from `prepare` or a later step of its phase returns 1 with one stderr line naming the worktree and the `prepare` step when the Design or Acceptance Criteria changed since then or the record is malformed. When the record cannot be written, `prepare` removes the new worktree (and the branch, when it created it) and raises a `broken` andon `prepare.design_snapshot_failed`. New `issuesmith.design_snapshot` module and `issuesmith.resume.design_state`.
- The develop line written by `config extract-line develop` now routes design and review to `claude` / `claude-opus-5-5` and implementation to `cursor` / `composer-2.5` (was `cursor` / `auto` for all three). `composer-2.5` needs a ghdag release whose `cursor` model list contains it (ghdag 0.165.2 does not).
- Renamed `ApiBreakConfig` to `ApiBrakeConfig` (old name kept as an alias) and renamed the private `queue._now_jst` helper to `_now_local`.

- New `issuesmith preexisting-failures list [--json]` command prints the base-branch failure records; `--json` matches the `issuesmith_preexisting_failures` MCP tool, which is now listed in `README.md` and `llms.txt`.
- A non-numeric `engines.<role>.timeout_sec` (including a boolean, which used to load as `1.0`) now raises `ConfigError` naming the key path instead of a plain `ValueError` or `TypeError`.
- `load_config` now raises `ConfigError` for a known optional section that is not a mapping, a non-mapping `engines.<role>` entry and an invalid `timezone`, and raises `ConfigError` with code `NOT_FOUND` when the explicit `path` or `ISSUESMITH_CONFIG` names a missing file.
- `dispatch` without arguments, `comments` with invalid, empty or non-object JSON on stdin, and `tier --body-file` with a missing or unreadable file now report `error[<CODE>]` plus a `hint:` line instead of printing the docstring or a traceback.

## 0.245.4 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
