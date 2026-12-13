"""Public export contract for issuesmith.verbs (sumipan/nexus#6560)."""
from __future__ import annotations

import issuesmith.verbs as verbs_mod
from issuesmith import verbs as issuesmith_verbs
from issuesmith.engine import (
    resolve as engine_resolve,
)
from issuesmith.engine import (
    run_guarded as engine_run_guarded,
)
from issuesmith.engine import (
    run_verified as engine_run_verified,
)
from issuesmith.gates.worktree import line_has_cjk
from issuesmith.ops.dispatch import map_step_result as dispatch_map_step_result
from issuesmith.verbs.finalize import close_issue as finalize_close_issue
from tests.conventions._util import REPO_ROOT

VERBS_PUBLIC_NAMES = frozenset(
    {
        "close_issue",
        "map_step_result",
        "resolve",
        "run_guarded",
        "run_verified",
    }
)


def test_verbs_public_exports():
    """issuesmith.verbs __all__ matches the contract; re-exports share definition objects."""
    assert frozenset(verbs_mod.__all__) == VERBS_PUBLIC_NAMES
    for name in VERBS_PUBLIC_NAMES:
        assert hasattr(issuesmith_verbs, name), f"verbs missing attribute {name}"
    assert issuesmith_verbs.run_guarded is engine_run_guarded
    assert issuesmith_verbs.run_verified is engine_run_verified
    assert issuesmith_verbs.resolve is engine_resolve
    assert issuesmith_verbs.map_step_result is dispatch_map_step_result
    assert issuesmith_verbs.close_issue is finalize_close_issue


def test_public_api_docs_are_english():
    """CHANGELOG Unreleased docs for the public API contain no CJK."""
    path = REPO_ROOT / "CHANGELOG.md"
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        assert not line_has_cjk(line), f"CHANGELOG.md:{line_no}: CJK in public API docs"
