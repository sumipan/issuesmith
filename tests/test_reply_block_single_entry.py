import io

from ghdag.dag import PIPELINE_WAIT_QUOTA, PIPELINE_WAIT_SLOT

from issuesmith.engine import (
    PIPELINE_REPLY_BLOCK_FAILED,
    _reply_block_error_detail,
    extract_status_values,
    failure_reason,
    text_without_reply_block,
    write_reply_block,
)
from issuesmith.gates.review import _violations_from_reply_block

FENCE = "```ghdag"
VALID = f"{FENCE}\nstatus: ok\ncode: DONE\n```\n"
INVALID = f"before text\n{FENCE}\nstatus: bogus\n```\nlast prose line\n"


def test_valid_block_followed_by_unclosed_fence():
    text = VALID + f"{FENCE}\nstatus: ok\n"
    assert extract_status_values(text) == ["DONE"]


def test_invalid_block_and_no_block():
    assert extract_status_values(INVALID) == [PIPELINE_REPLY_BLOCK_FAILED]
    assert extract_status_values("just prose\n") == []


def test_text_without_reply_block_invalid():
    out = text_without_reply_block(INVALID)
    assert "```" not in out
    assert "status: bogus" not in out
    assert "before text" in out
    assert "last prose line" in out


def test_failure_reason_last_prose_line():
    assert failure_reason(INVALID) == "last prose line"


def test_reply_block_error_detail():
    detail = _reply_block_error_detail(INVALID)
    assert detail is not None and detail.startswith("REPLY_BLOCK_INVALID: ")
    assert _reply_block_error_detail(VALID) is None


def test_violations_from_reply_block():
    assert _violations_from_reply_block("no block\n", "s1") is None
    violations = _violations_from_reply_block(INVALID, "s1")
    assert violations is not None and len(violations) == 1
    assert violations[0].rule_id == "review.s1.engine_error"


def _block(*lines: str) -> str:
    return "\n".join([FENCE, *lines, "```", ""])


def test_wait_slot_block():
    text = _block("status: wait_slot", "engines: [claude]")
    assert extract_status_values(text) == [PIPELINE_WAIT_SLOT]
    assert PIPELINE_WAIT_SLOT == "WAIT_SLOT"


def test_wait_quota_block():
    text = _block("status: wait_quota", "engines: [claude]")
    assert extract_status_values(text) == [PIPELINE_WAIT_QUOTA]


def test_rejected_block():
    assert extract_status_values(_block("status: rejected", "reason: x")) == []


def test_failed_block_with_code():
    assert extract_status_values(_block("status: failed", "code: CP2")) == ["CP2_FAILED"]


def test_wait_slot_round_trip():
    sink = io.StringIO()
    write_reply_block(sink, outcome="wait_slot", engines=["claude"])
    assert extract_status_values(sink.getvalue()) == ["WAIT_SLOT"]
