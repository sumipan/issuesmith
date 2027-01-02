"""_dependency_refs_unresolved reads the whole dependencies section."""

from __future__ import annotations

import pytest

from issuesmith.config import get_config
from issuesmith.milestone import _dependency_refs_unresolved

pytestmark = pytest.mark.usefixtures("tmp_config")


def test_unresolved_plan_ref_below_h3_is_reported():
    h = get_config().sections["dependencies"]
    body = f"## {h}\n\n### Children\n\n| # | dep |\n|---|---|\n| 1 | x |\n\n## Next\n"
    assert _dependency_refs_unresolved(body) == [
        "unresolved plan ref #1 in dependency table"
    ]


def test_ref_after_next_h2_is_ignored():
    h = get_config().sections["dependencies"]
    body = f"## {h}\n\nnone\n\n## Next\n\n| 1 | x |\n"
    assert _dependency_refs_unresolved(body) == []
