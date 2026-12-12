# Design recovery

Issue: ${issue_number}

${execution_constraints}

## Task

Read only the verification report file `${verify_report_filename}`. Fix the issue body where the report says to; leave everything else unchanged. Update the issue with `python3 -m issuesmith gh issue edit ${issue_number} --body-file <file>`.

Do not write success status markers in the body; the engine emits those.