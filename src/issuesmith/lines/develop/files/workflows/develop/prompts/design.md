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

Do not write success status markers in the body; the engine emits those.