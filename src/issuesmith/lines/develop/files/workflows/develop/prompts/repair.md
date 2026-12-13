# Repair order

Issue: ${issue_number}
Worktree: ${worktree_path}
Branch: ${branch}
Base: ${base_branch}

## Violations

${repair_violations}

## Origin step

${repair_step_origin}

## Commits on this branch (ahead of base)

${previous_commits}

Fix only the listed violations with the smallest possible diff, then commit.

If fixing a violation would require changes outside the allowed scope described in
the violations block, make no changes. Explain why and end your reply with one
top-level reply block:

```ghdag
status: failed
code: REPAIR
```

If you fixed the violations and committed, end your reply with one top-level reply
block:

```ghdag
status: ok
code: REPAIR_DONE
```