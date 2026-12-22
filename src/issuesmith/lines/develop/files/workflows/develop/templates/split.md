#!/usr/bin/env bash
# develop/split — Issue #${issue_number}
set -euo pipefail
exec python3 -m issuesmith dispatch split \
  "issue_number=${issue_number}" \
  "target_repo=${target_repo}" \
  "issue_repo=${issue_repo}" \
  "workflow_name=develop" \
  "handler_name=split"