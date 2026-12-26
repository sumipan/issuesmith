# Polish child issue draft

Parent issue: ${issue_number} — split row ${row_number}: ${row_title}

${execution_constraints}

## Task

Read the draft at `${child_body_file}` and polish it for readability in place. Do not fetch the parent issue; the draft already contains the sub-design, change-target table, and acceptance criteria.

Do not add new design. Do not change the leading YAML block, the dependencies section, the change-target table, or the acceptance-criteria checklist.

Do not change the text between `<!-- issuesmith:parent-section:begin -->` and `<!-- issuesmith:parent-section:end -->`; those blocks are copied from the parent and are restored after polish.

Do not create, edit, or label Issues.

Do not emit success status markers in your output; the step uses the draft when markers appear.