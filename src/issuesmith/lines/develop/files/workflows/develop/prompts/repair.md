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

## Earlier repairs in this step (do not revert)

${repair_history}

If the "Earlier repairs" section lists fixes, keep them. Fix the current violations
without undoing those diffs. If a current violation can only be fixed by undoing an
earlier fix, make no changes, explain the conflict, and end with the failed reply
block below.

Fix only the listed violations with the smallest possible diff, then commit.

Never rewrite existing commits: do not run git commit --amend, git rebase,
git reset, git commit --fixup / --squash, or git push --force. Add new commits
on top of the current HEAD instead.

If fixing a violation would require changes outside the allowed scope described in
the violations block, make no changes. Explain why. Before the failed reply block, write one line per
file you would need to change, in the form `widen: <repository-relative path>`
(one path per line, no globs, no directories). Then end your reply with one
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