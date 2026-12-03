"""Dispatch template render enforces placeholders via ``Template.get_identifiers()`` (#8664)."""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith.ops.dispatch import render


def test_dispatch_render_reports_missing_template_variables(tmp_path: Path) -> None:
    (tmp_path / "step.md").write_text("hello $present $missing\n", encoding="utf-8")
    with pytest.raises(KeyError, match="undefined variables"):
        render("step", {"present": "ok"}, template_dir=tmp_path)


def test_dispatch_render_substitutes_known_placeholders(tmp_path: Path) -> None:
    (tmp_path / "step.md").write_text("hello $name\n", encoding="utf-8")
    body, _digest = render("step", {"name": "world"}, template_dir=tmp_path)
    assert body == "hello world\n"
