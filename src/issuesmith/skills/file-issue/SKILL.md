---
name: file-issue
description: Write Issues the production line accepts and enqueue them. Use when drafting, splitting, or filing work for issuesmith.
---

# File an Issue

Covers drafting through a single enqueue. Read command output for which gates apply and what the queue will do—do not copy gate names, step order, or label rules into this file.

Section titles follow the host language pack. Default English headings include **Background**, **Dependencies**, **Design**, **Changed Files**, **Acceptance Criteria**, **Milestone**, **Sub-issue Plan**, **Migration Steps**, and **Impact Survey**. Confirm live names with `issuesmith config show` (MCP: `issuesmith_config_show`) (`language.sections`, `language.no_deps_word`, `language.sub_plan_columns`, `language.change_table_columns`).

## Issue kind

| Kind | Use when |
|------|----------|
| Design | New behavior or non-trivial change needing a design section |
| Small fix | Bug, typo, or narrow change |
| Milestone parent | Split plan, multiple repos, or three or more children |

## Body structure

1. **Leading YAML** (fenced): `target_repo`, `base_branch`, `allow_paths`. Pick `target_repo` from `issuesmith config show` → `supported_repos`. One Issue targets one repo. List concrete paths in `allow_paths`—no broad `**` globs.
2. **Sections** per the language pack. **Dependencies**: only `language.no_deps_word` or lines `- #N`. **Changed files** table: four columns from `language.change_table_columns`. **Acceptance criteria**: YAML block (`paths_must_exist`, `paths_must_not_exist`, `references_must_resolve`) plus checkbox lines (one verifiable input→output claim per line).
3. **Human-only verification** (production, live systems): plain bullets, not checkboxes—unchecked boxes block acceptance checks on the line.
4. **Milestone parent**: sub-issue plan table (`language.sub_plan_columns`) and label `scope:milestone`. Link children via GitHub sub-issue links; never attach child phase labels by hand.
5. **Migration** (data or persistent state): label `scope:migration` plus **Impact Survey** and **Migration Steps** sections.

## Verify facts before filing

Against `origin/<base_branch>` in the target repo (`git fetch`, `git grep`, `git ls-tree`): named files and symbols exist; every referrer of removed or renamed items is listed in `allow_paths`.

## Gate preflight

```bash
issuesmith gate-preflight --step <step> --body-file <file> [--labels-file <file>]
```

`<step>` is a key from `issuesmith config show` → `steps`. On failure, fix the body using `fix_hint` from the command.

For Issue bodies produced at a `steps.<id>.verify: design_doc` step, run the full design-doc gate bundle on the draft with `issuesmith verify <step> --body-file <file> --json` (not `gate-preflight --step`, which only covers that step's `requires` issue gates). Read scope limits from the JSON `limits` field instead of copying threshold numbers into the document.

## Create the Issue

```bash
issuesmith gh issue create --title <title> --body-file <file>
```

Always pass `--body-file` when the body contains code fences. For `issuesmith gh …`, accepted flags appear in the usage hint (not full `--help`).

## Enqueue

```bash
issuesmith queue enqueue --issue N --phase <phase> \
  --source <source> --actor-kind {human|automation} \
  --priority {high|normal|low} --requested-by <name>
```

MCP: `issuesmith_queue_enqueue`. The tool always enqueues as automation and never forces. Take `<phase>` from `issuesmith config show` → `phases` (MCP `issuesmith_config_show`); the accepted names come from `phases[].name` in the config, so this file lists none.

Do not add or remove `issuesmith:*` labels manually. After one enqueue, stop—use the operate-line skill to observe progress later.