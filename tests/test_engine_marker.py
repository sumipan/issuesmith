"""Verify extract_status_values reads pipeline status from ghdag reply blocks only."""

from __future__ import annotations

import io

from ghdag.dag import parse_reply_block

from issuesmith.engine import emit_pipeline_reply, extract_status_values


def test_legacy_standalone_pipeline_status_line_is_ignored():
    """Refs #9918 AC1 — bare PIPELINE_STATUS lines are not status values."""
    assert extract_status_values("ok\nPIPELINE_STATUS: IMPL_DONE\n") == []


def test_reply_block_supersedes_legacy_pipeline_status():
    """Refs #9918 AC2 — reply block wins over legacy-looking lines in the body."""
    stdout = (
        "PIPELINE_STATUS: IMPL_FAILED\n"
        "```ghdag\n"
        "status: ok\n"
        "code: IMPL_DONE\n"
        "```\n"
    )
    assert extract_status_values(stdout) == ["IMPL_DONE"]


def test_emit_pipeline_reply_after_unterminated_output_is_parsed():
    """Refs #7728 — reply block after unterminated LLM output still parses."""
    buf = io.StringIO()
    buf.write("```ghdag\nstatus: ok\ncode: CP2_PASS\n```")
    emit_pipeline_reply("CP2_DONE", sink=buf, outcome="ok")
    parsed = parse_reply_block(buf.getvalue())
    assert parsed is not None
    assert parsed.status == "ok"
    assert parsed.code == "CP2_DONE"


def test_emit_pipeline_reply_fence_starts_at_line_head():
    """Refs #7728 — emit_reply fence must not glue to prior output on the same line."""
    buf = io.StringIO()
    buf.write("abc")
    emit_pipeline_reply("IMPL_FAILED", sink=buf)
    lines = buf.getvalue().splitlines()
    assert "```ghdag" in lines
    assert not any("```ghdag" in line and line != "```ghdag" for line in lines)
