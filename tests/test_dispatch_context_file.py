"""``expand_context_file`` and ``dispatch`` with a ``context_file`` argument."""

from __future__ import annotations

import json

import pytest

from issuesmith.ops import dispatch


def test_merges_file_keys_drops_context_file_and_deletes_the_file(tmp_path):
    path = tmp_path / "ctx.json"
    path.write_text(json.dumps({"diff": "d\u00e9", "a": "file"}), encoding="utf-8")

    merged = dispatch.expand_context_file(
        {"issue_number": "1", "a": "argv", "context_file": str(path)}
    )

    assert merged == {"issue_number": "1", "a": "file", "diff": "d\u00e9"}
    assert not path.exists()


def test_context_without_context_file_is_returned_unchanged():
    context = {"issue_number": "1"}

    assert dispatch.expand_context_file(context) is context


@pytest.mark.parametrize("content", [None, "{not json", "[1]", '{"a": 1}', '{"a": null}'])
def test_bad_context_file_raises_value_error_with_path(tmp_path, content):
    path = tmp_path / "ctx.json"
    if content is not None:
        path.write_text(content)

    with pytest.raises(ValueError, match="ctx.json"):
        dispatch.expand_context_file({"context_file": str(path)})


def test_main_reports_invalid_value_for_a_missing_context_file(
    tmp_config, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))

    rc = dispatch.main(["review", "issue_number=1", f"context_file={tmp_path / 'nope.json'}"])

    assert rc != 0
    assert "error[INVALID_VALUE]" in capsys.readouterr().err
