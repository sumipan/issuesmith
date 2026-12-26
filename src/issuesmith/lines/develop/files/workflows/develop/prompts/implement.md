# Implementation order

Issue: ${issue_number}
Worktree: ${worktree_path}
Branch: ${branch}

## Allowed paths

${allow_paths}

Do not edit files outside this list.

If the change cannot be finished without files outside the allowed paths, make no commit, explain why in one or two sentences, and write one line per file as `widen: <repository-relative path>` (one path per line, no globs, no directories).

${stale_design_note}
## Issue body

${issue_body}

## Finish

- Run the project's tests and fix failures caused by your change.
- Commit your changes on the current branch. Use a commit message of the form `type(scope): summary`.
- Do not push. The line pushes the branch itself.