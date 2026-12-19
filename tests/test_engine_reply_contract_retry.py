"""Guarded orders retry malformed reply blocks once (#8302, #9275)."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from ghdag.dag import REPLY_BLOCK_INFO, ReplyBlockError, parse_reply_block

from issuesmith.engine import (
    _REPLY_PROBLEMS_EXAMPLE,
    PIPELINE_REPLY_BLOCK_FAILED,
    _render_reply_retry_order,
    _run_guarded_order,
    extract_status_values,
)


@pytest.fixture(autouse=True)
def _clear_task_uuid(monkeypatch) -> None:
    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)

_MALFORMED_OK = (
    "```ghdag\n"
    "status: ok\n"
    "The p1 repair for issue #8289 is complete.\n"
    "code: REPAIR_DONE\n"
    "```\n"
)
_WELLFORMED_REPAIR = "```ghdag\nstatus: ok\ncode: REPAIR_DONE\n```\n"
_WELLFORMED_IMPL = "```ghdag\nstatus: ok\ncode: IMPL_DONE\n```\n"
_FAILED_IMPL = "```ghdag\nstatus: failed\ncode: IMPL\n```\n"


def _make_proc(
    returncode: int,
    stdout: str,
    *,
    engine_used: str = "cursor",
) -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = ""
    proc.engine_used = engine_used
    proc.failure_class = None
    return proc


def test_malformed_reply_fixture_is_rejected_by_parser() -> None:
    """Refs #9275 AC2 — prose inside the fence is rejected by reply-block parsing."""
    with pytest.raises(ReplyBlockError):
        parse_reply_block(_MALFORMED_OK)
    assert extract_status_values(_MALFORMED_OK) == [PIPELINE_REPLY_BLOCK_FAILED]


def test_malformed_reply_is_retried_and_succeeds(tmp_path: Path, capsys) -> None:
    """Refs #9275 AC1 — one unparseable reply is re-ordered once and can succeed."""
    calls: list[dict[str, object]] = []

    def fake_execute(role, content, **kwargs):
        calls.append({"role": role, "content": content, **kwargs})
        if len(calls) == 1:
            return _make_proc(0, _MALFORMED_OK, engine_used="cursor")
        return _make_proc(0, _WELLFORMED_REPAIR, engine_used="cursor")

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", side_effect=fake_execute),
    ):
        rc, stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["REPAIR_DONE"],
            "REPAIR_FAILED",
            cwd=str(tmp_path),
        )

    assert rc == 0
    assert stdout == _WELLFORMED_REPAIR
    assert len(calls) == 2
    assert calls[1]["role"] == "implementation"
    assert calls[1]["cwd"] == str(tmp_path)
    assert calls[1]["engine"] == "cursor"
    assert "reply block could not be parsed" in str(calls[1]["content"])
    assert _MALFORMED_OK[-80:] in str(calls[1]["content"])
    err = capsys.readouterr().err
    assert "[issuesmith-engine] reply contract retry:" in err


def test_retry_still_malformed_fails_with_contract_violation(capsys) -> None:
    """Refs #9918 AC4 — legacy-only status after retry still fails contract violation."""
    legacy_only = "ok\nPIPELINE_STATUS: REPAIR_DONE\n"
    execute = MagicMock(
        side_effect=[
            _make_proc(0, legacy_only),
            _make_proc(0, legacy_only),
        ]
    )

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", execute),
    ):
        rc, _stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["REPAIR_DONE"],
            "REPAIR_FAILED",
        )

    assert rc == 1
    assert execute.call_count == 2
    out = capsys.readouterr().out
    assert (
        "REASON: status contract violated: no reply block with a status code was found"
        in out
    )


def test_wellformed_reply_is_not_retried() -> None:
    """Refs #8302 AC3 — a valid success reply is not re-executed."""
    execute = MagicMock(return_value=_make_proc(0, _WELLFORMED_IMPL))
    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", execute),
    ):
        rc, stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["IMPL_DONE"],
            "IMPL_FAILED",
        )

    assert rc == 0
    assert stdout == _WELLFORMED_IMPL
    assert execute.call_count == 1


def test_nonzero_exit_is_not_retried() -> None:
    """Refs #8302 AC4 — non-zero exit does not trigger reply-shape retry."""
    execute = MagicMock(return_value=_make_proc(1, ""))
    sink = io.StringIO()
    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", execute),
    ):
        rc, _stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["IMPL_DONE"],
            "IMPL_FAILED",
            out=sink,
        )

    assert rc == 1
    assert execute.call_count == 1
    assert "REASON: role process exited with code 1" in sink.getvalue()


def test_single_failure_status_is_not_retried() -> None:
    """Refs #8302 AC5 — one allowed failure code is not treated as shape violation."""
    execute = MagicMock(return_value=_make_proc(0, _FAILED_IMPL))
    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", execute),
    ):
        rc, _stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["IMPL_DONE"],
            "IMPL_FAILED",
        )

    assert rc == 1
    assert execute.call_count == 1


def test_retry_writes_only_retry_stdout_to_sink() -> None:
    """Refs #9275 AC3 — sink keeps only the retried stdout on success."""
    sink = io.StringIO()
    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch(
            "issuesmith.engine._execute",
            side_effect=[
                _make_proc(0, _MALFORMED_OK),
                _make_proc(0, _WELLFORMED_REPAIR),
            ],
        ),
    ):
        rc, _stdout = _run_guarded_order(
            "implementation",
            "fake.md",
            [],
            ["REPAIR_DONE"],
            "REPAIR_FAILED",
            out=sink,
        )

    assert rc == 0
    body = sink.getvalue()
    assert _MALFORMED_OK not in body
    assert extract_status_values(body) == ["REPAIR_DONE"]
    block = parse_reply_block(body)
    assert block is not None and block.code == "REPAIR_DONE"
    assert REPLY_BLOCK_INFO in body


_UNQUOTED_COLON_PROBLEMS = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2\n"
    "problems:\n"
    "  - a: b c: d\n"
    "```\n"
)
_NON_STRING_PROBLEMS = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2\n"
    "problems:\n"
    "  - file: a.py\n"
    "```\n"
)
_CP2_WELLFORMED = "```ghdag\nstatus: failed\ncode: CP2\n```\n"


def test_retry_order_carries_yaml_error_for_unquoted_colons() -> None:
    """Refs #10350 AC1 — retry order cites YAML parse location for bad problems."""
    calls: list[dict[str, object]] = []

    def fake_execute(role, content, **kwargs):
        calls.append({"role": role, "content": content, **kwargs})
        if len(calls) == 1:
            return _make_proc(0, _UNQUOTED_COLON_PROBLEMS)
        return _make_proc(0, _CP2_WELLFORMED)

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", side_effect=fake_execute),
    ):
        _run_guarded_order(
            "review",
            "fake.md",
            [],
            ["CP2_DONE"],
            "CP2_FAILED",
        )

    retry = str(calls[1]["content"])
    assert "reply block could not be parsed: REPLY_BLOCK_INVALID:" in retry
    assert "invalid YAML in reply block" in retry
    assert "line 4" in retry


def test_retry_order_carries_non_string_problems_error() -> None:
    """Refs #10350 AC2 — retry order cites non-string problems entries."""
    calls: list[dict[str, object]] = []

    def fake_execute(role, content, **kwargs):
        calls.append({"role": role, "content": content, **kwargs})
        if len(calls) == 1:
            return _make_proc(0, _NON_STRING_PROBLEMS)
        return _make_proc(0, _CP2_WELLFORMED)

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", side_effect=fake_execute),
    ):
        _run_guarded_order(
            "review",
            "fake.md",
            [],
            ["CP2_DONE"],
            "CP2_FAILED",
        )

    retry = str(calls[1]["content"])
    assert "problems entries must be strings" in retry


def test_retry_order_problems_example_parses_as_strings() -> None:
    """Refs #10350 AC3 — embedded problems example is valid reply-block YAML."""
    retry = _render_reply_retry_order(
        "body", "reply block could not be parsed", ["CP2_DONE"], "CP2_FAILED"
    )
    assert _REPLY_PROBLEMS_EXAMPLE in retry
    text = (
        f"```ghdag\nstatus: failed\ncode: CP2\n{_REPLY_PROBLEMS_EXAMPLE}```\n"
    )
    block = parse_reply_block(text)
    assert block is not None
    assert block.status == "failed"
    assert block.code == "CP2"
    assert block.problems == (
        "src/a.py: the check is missing: add it",
        "- multi-line finding: kept as one string",
    )


def test_missing_reply_block_retry_keeps_violation_and_single_retry() -> None:
    """Refs #10350 AC4 — missing block keeps summary; only one retry."""
    plain_body = "Completed review with no reply fence.\n"
    execute = MagicMock(
        side_effect=[
            _make_proc(0, plain_body),
            _make_proc(0, plain_body),
        ]
    )

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", execute),
    ):
        rc, _stdout = _run_guarded_order(
            "review",
            "fake.md",
            [],
            ["CP2_DONE"],
            "CP2_FAILED",
        )

    assert rc == 1
    assert execute.call_count == 2
    retry = str(execute.call_args_list[1].args[1])
    assert "no reply block with a status code was found" in retry
    assert "invalid YAML" not in retry


_MALFORMED_CP2 = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2_FAIL\n"
    "problems:\n"
    "  - run: [scripts/start] と commands: を消す\n"
    "```\n"
)
_QUOTED_CP2 = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2_FAIL\n"
    "problems:\n"
    '  - "run: [scripts/start] と commands: を消す"\n'
    "```\n"
)


def test_retry_order_includes_parse_error_and_quote_rule() -> None:
    """Refs #10353 AC2 — retry cites YAML error and colon-quoting rules."""
    calls: list[dict[str, object]] = []

    def fake_execute(role, content, **kwargs):
        calls.append({"role": role, "content": content, **kwargs})
        if len(calls) == 1:
            return _make_proc(0, _MALFORMED_CP2)
        return _make_proc(0, _QUOTED_CP2)

    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", side_effect=fake_execute),
    ):
        _run_guarded_order(
            "review",
            "fake.md",
            [],
            ["CP2_PASS"],
            "CP2_FAIL",
        )

    retry = str(calls[1]["content"])
    assert "REPLY_BLOCK_INVALID" in retry
    assert "expected <block end>" in retry
    assert 'Quote any value that contains ": " with double quotes' in retry
    assert "Keep the same status, code and every problems item" in retry


@pytest.mark.parametrize(
    ("second_stdout", "expected_stderr"),
    [
        (
            _QUOTED_CP2,
            "[issuesmith-engine] reply contract retry result: parsed",
        ),
        (
            _MALFORMED_CP2,
            "[issuesmith-engine] reply contract retry result: still invalid: "
            "reply block could not be parsed",
        ),
    ],
)
def test_retry_result_line(
    second_stdout: str, expected_stderr: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refs #10353 AC3 — stderr records whether the retried reply block parsed."""
    with (
        patch("issuesmith.engine._render_template", return_value="order"),
        patch(
            "issuesmith.engine._execute",
            side_effect=[
                _make_proc(0, _MALFORMED_CP2),
                _make_proc(0, second_stdout),
            ],
        ),
    ):
        _run_guarded_order(
            "review",
            "fake.md",
            [],
            ["CP2_PASS"],
            "CP2_FAIL",
        )

    assert expected_stderr in capsys.readouterr().err
