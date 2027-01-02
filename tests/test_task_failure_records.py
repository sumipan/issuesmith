from __future__ import annotations

import pytest

from issuesmith.task_failure import COMMENT_MARKER, format_record, parse_records, redact_secrets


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


_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize(
    ("secret", "name"),
    [
        (_KEY, "private_key"),
        ("gho_" + "A1" * 15, "github_token"),
        ("ghs_" + "B2" * 15, "github_token"),
        ("ghp_" + "C3" * 18, "github_token"),
        ("github_pat_" + "D4_" * 10, "github_pat"),
        ("sk-" + "e5F6" * 6, "api_key"),
        ("sk-ant-" + "g7H8" * 6, "api_key"),
        ("sk-proj-" + "i9J0" * 6, "api_key"),
        ("AKIA" + "K1L2M3N4O5P6Q7R8", "aws_access_key_id"),
    ],
)
def test_redact_secrets_replaces_each_pattern(secret: str, name: str) -> None:
    text = f"before {secret} after"

    assert redact_secrets(text) == f"before [REDACTED:{name}] after"


def test_redact_private_key_without_end_line_runs_to_the_end() -> None:
    text = "head\n-----BEGIN PRIVATE KEY-----\nabc\ndef"

    assert redact_secrets(text) == "head\n[REDACTED:private_key]"


def test_redact_url_credentials_keeps_the_rest() -> None:
    text = "fatal: https://x-access-token:s3cr3tValue@github.com/o/r failed"

    assert redact_secrets(text) == (
        "fatal: https://x-access-token:[REDACTED:url_credentials]@github.com/o/r failed"
    )


def test_redact_keeps_text_without_secrets_and_error_codes() -> None:
    text = "error[CONFIG_ERROR]: All engines paused for role review"

    assert redact_secrets(text) == text


def test_redacted_tail_round_trips_through_record() -> None:
    tail = redact_secrets("x ghp_" + "Z9" * 18 + "\nerror[CONFIG_ERROR]")
    body = COMMENT_MARKER + "\n" + format_record(
        task_uuid="u1", step="s", returncode=1, failure_class="c", stderr_tail=tail
    )

    assert parse_records(body)[0]["stderr_tail"] == tail
