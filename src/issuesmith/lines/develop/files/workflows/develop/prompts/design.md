# Design order

Issue: ${issue_number}

${execution_constraints}

## Task

Read the issue body:

```bash
python3 -m issuesmith gh issue view ${issue_number} --json body
```

Inspect code in the target repository. Rewrite the issue body so the design, change-target table, and acceptance criteria pass design-doc verification. Use section titles from the configured language pack (`python3 -m issuesmith config show` → `sections`). Update the issue:

```bash
python3 -m issuesmith gh issue edit ${issue_number} --body-file <file>
```

If the work is too large for one issue, either declare that you will not split it here or add a phased split plan.

In a split plan, a child sees only its own `#### Sub N` block. When a block relies on a section of the parent issue, name it as `<parent issue label> § "<heading>"`, for example `Parent issue § "Shared contract"` (the label is `parent_issue_label` in the language pack). The heading must equal one H2 or H3 heading of the issue body exactly once, and the section must not contain a `#### Sub N:` block. The split step copies that section into the child; a heading that is missing or ambiguous makes the split plan invalid. Do not write "see section X of the parent issue" without this form.

Do not write success status markers in the body; the engine emits those.

## Choosing allow_paths

1. List the names that the change adds, renames, removes or alters: functions, methods, classes, config keys, constants and command options.
2. Search the whole repository for each name, including tests and documentation. A file that defines, registers, calls, fakes or asserts on the name belongs in `allow_paths` when the change can make it wrong.
3. Include files that enumerate all names of the same kind: registries, schemas, export lists, convention tests and documentation tables. For a new name, search for an existing sibling name to find these places.
4. Include tests that fix the current call signature or output of what you change.
5. Prefer listing a test file that may need an update over leaving it out. Do not list unrelated files.
6. In the design section of the issue body, write the searches you ran and the files that each search added.