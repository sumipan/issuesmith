"""run_verified on_failure callback and failure_reason extraction (refs #9643)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from issuesmith.engine import VerifiedFailure, failure_reason, run_verified


def _make_proc(returncode: int, stdout: str, *, stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    proc.engine_used = "cursor"
    proc.failure_class = None
    return proc


@pytest.mark.parametrize(
    ("stdout", "expected_reason"),
    [
        (
            "context\n```ghdag\nstatus: failed\ncode: DESIGN\nreason: blocked on scope\n```",
            "blocked on scope",
        ),
        (
            "Cannot finish design\nPIPELINE_STATUS: DESIGN_FAILED\n",
            "Cannot finish design",
        ),
        (
            "legacy stop\nPIPELINE_STATUS: DESIGN_FAILED\n",
            "legacy stop",
        ),
        (
            "fallback\n```ghdag\nstatus: failed\ncode: DESIGN\nreason: a: b\n```\n",
            "fallback",
        ),
        (
            "```ghdag\nstatus: failed\ncode: DESIGN\n```\n",
            "",
        ),
        (
            "cause: x\n```ghdag\nstatus: failed\ncode: DESIGN\n```\n",
            "cause: x",
        ),
        (
            "summary\n```ghdag\nstatus: failed\ncode: DESIGN\n```\nsample:\n```text\n```ghdag\nquoted line\n```\n",
            "quoted line",
        ),
    ],
    ids=[
        "reply_block_reason",
        "line_before_status",
        "legacy_line_before_status",
        "unparseable_block_reason",
        "no_reason",
        "line_before_reply_block_without_reason",
        "nested_fence_after_reply_block",
    ],
)
def test_main_order_failure_invokes_on_failure_as_declined_with_reason(
    tmp_path, stdout: str, expected_reason: str,
) -> None:
    """Refs #9643 AC-1 — declined once with failure_reason detail from main order stdout."""
    template = tmp_path / "order.md"
    template.write_text("order", encoding="utf-8")
    captured: list[VerifiedFailure] = []

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(0, stdout),
        ):
            rc = run_verified(
                "design",
                str(template),
                [],
                [],
                "DESIGN_FAILED",
                verify_cmd="true",
                recover_template=str(template),
                emit_status="DESIGN_DONE",
                on_failure=captured.append,
            )

    assert rc == 1
    assert len(captured) == 1
    assert captured[0].kind == "declined"
    assert captured[0].detail == expected_reason
    assert failure_reason(stdout) == expected_reason


def test_verify_exhaustion_invokes_on_failure_once_with_full_report(tmp_path) -> None:
    """Refs #9643 AC-2 — verify_failed carries the last verify report."""
    template = tmp_path / "order.md"
    template.write_text("order", encoding="utf-8")
    report = "rule_id: design_lint\nmessage: heading missing\n"
    captured: list[VerifiedFailure] = []

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(0, ""),
        ):
            with patch(
                "issuesmith.engine._run_verify_command",
                side_effect=[(1, report), (1, report)],
            ):
                with patch("issuesmith.engine.resolve") as mock_resolve:
                    mock_resolve.return_value = MagicMock(
                        engine="cursor", model="m",
                    )
                    with patch("issuesmith.engine._record_task_metrics"):
                        rc = run_verified(
                            "design",
                            str(template),
                            [],
                            [],
                            "DESIGN_FAILED",
                            verify_cmd="verify",
                            recover_template=str(template),
                            max_loops=1,
                            emit_status="DESIGN_DONE",
                            on_failure=captured.append,
                        )

    assert rc == 1
    assert len(captured) == 1
    assert captured[0] == VerifiedFailure("verify_failed", report)


@pytest.mark.parametrize(
    ("setup", "expected_kind", "expected_detail"),
    [
        (
            "main_no_status",
            "process_failed",
            "engine died with no markers",
        ),
        (
            "recovery_exit",
            "process_failed",
            "recovery process exited with code 3",
        ),
    ],
    ids=["main_process_exit", "recovery_process_exit"],
)
def test_process_failures_use_process_failed_kind(
    tmp_path, setup: str, expected_kind: str, expected_detail: str,
) -> None:
    """Refs #9643 AC-3 — process_failed for order or recovery process exits."""
    template = tmp_path / "order.md"
    template.write_text("order", encoding="utf-8")
    captured: list[VerifiedFailure] = []

    if setup == "main_no_status":
        execute = _make_proc(1, "engine died with no markers")
        verify_results: list[tuple[int, str]] = []
    else:
        execute = _make_proc(0, "")
        verify_results = [
            (1, "still bad\n"),
            (1, "still bad\n"),
        ]

    def fake_execute(*_args, **_kwargs):
        if setup == "recovery_exit" and fake_execute.calls == 1:
            fake_execute.calls += 1
            return _make_proc(3, "")
        fake_execute.calls += 1
        return execute

    fake_execute.calls = 0

    patches = [
        patch("issuesmith.engine._render_template", return_value="order"),
        patch("issuesmith.engine._execute", side_effect=fake_execute),
    ]
    if setup == "recovery_exit":
        patches.append(
            patch(
                "issuesmith.engine._run_verify_command",
                side_effect=verify_results,
            ),
        )
        patches.append(patch("issuesmith.engine.resolve", return_value=MagicMock(
            engine="cursor", model="m",
        )))
        patches.append(patch("issuesmith.engine._record_task_metrics"))

    ctx: list = []
    for p in patches:
        ctx.append(p)
    with ctx[0], ctx[1]:
        extra = ctx[2:]
        if extra:
            with extra[0], extra[1], extra[2]:
                rc = run_verified(
                    "design",
                    str(template),
                    [],
                    [],
                    "DESIGN_FAILED",
                    verify_cmd="verify",
                    recover_template=str(template),
                    max_loops=1,
                    emit_status="DESIGN_DONE",
                    on_failure=captured.append,
                )
        else:
            rc = run_verified(
                "design",
                str(template),
                [],
                [],
                "DESIGN_FAILED",
                verify_cmd="true",
                recover_template=str(template),
                emit_status="DESIGN_DONE",
                on_failure=captured.append,
            )

    assert rc == 1
    assert len(captured) == 1
    assert captured[0].kind == expected_kind
    assert captured[0].detail == expected_detail
