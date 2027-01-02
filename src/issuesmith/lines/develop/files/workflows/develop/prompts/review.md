# Review order

Review the implementation against the Issue acceptance criteria.

## Issue body

${issue_body}

## Diff

${diff}

## Prior review findings

${previous_findings}

## Repair diff (changes since the last repair)

${repair_diff}

When `${previous_findings}` is non-empty, this is a re-review after repair. In that case:

- Judge only (a) whether each item listed under **Prior review findings** is fixed in **Repair diff**, and (b) whether **Repair diff** introduces new problems.
- Do not use **Diff** for re-review decisions; it reflects the branch before the last repair.
- Do not report new findings on code that is unchanged in **Repair diff** (areas not touched by the repair).
- For an item still not fixed, repeat the same wording as in **Prior review findings** so the runner can match fingerprints.

On pass, emit one top-level reply block:

```ghdag
status: ok
code: REVIEW_PASS
```

On fail, do not use body headings or bullet lists for findings. Emit one top-level reply block with one problem per `problems` item:

```ghdag
status: failed
code: REVIEW
problems:
  - '<problem 1>'
  - |
    <problem 2, may span lines>
```

Each `problems` item is one string, in single quotes (double any single quote inside) or as a `- |` block, because ` #` and `: ` in an unquoted item change its meaning.