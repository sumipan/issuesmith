from __future__ import annotations

from issuesmith.task_failure import COMMENT_MARKER, format_record, parse_records


def test_bullet_only_comment_is_not_read() -> None:
    body = (
        f"{COMMENT_MARKER}\n"
        "- task: `u1`\n- step: `implement`\n- failure class: `test`\n- exit code: `2`\n\n"
        "```text\nboom\n```\n"
    )
    assert parse_records(body) == []


def test_format_record_round_trip() -> None:
    body = COMMENT_MARKER + "\n" + format_record(
        task_uuid="u1", step="implement", returncode=2, failure_class="test", stderr_tail="boom"
    )
    assert parse_records(body) == [
        {"task": "u1", "step": "implement", "returncode": 2, "failure_class": "test", "stderr_tail": "boom"}
    ]
