"""get_unchecked_count covers subheadings and * bullets and stops at the next H2."""

from __future__ import annotations

import pytest

from issuesmith.config import get_config
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count

pytestmark = pytest.mark.usefixtures("tmp_config")


def _body(section: str) -> str:
    h = get_config().sections["acceptance_criteria"]
    return f"## {h}\n\n{section}\n## Next\n\n- [ ] outside\n"


def test_item_below_h3_is_counted():
    assert get_unchecked_count(_body("- [ ] a\n\n### sub\n\n- [ ] b\n")) == 2


def test_star_items_are_counted():
    assert get_unchecked_count(_body("* [ ] a\n- [x] b\n")) == 1


def test_next_h2_is_excluded():
    assert get_unchecked_count(_body("- [x] a\n")) == 0


def test_missing_section_is_zero():
    assert get_unchecked_count("## Other\n\n- [ ] a\n") == 0
