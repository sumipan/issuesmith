"""Engine stdout carries only issuesmith reply blocks; LLM text goes to stderr.

Refs #8896 — segment orders must not mix LLM prose with the final reply block on stdout.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from ghdag.dag import parse_reply_block

_LLM_SUCCESS_NO_TRAILING_NL = (
    "作業しました。\n```ghdag\nstatus: ok\ncode: IMPL_DONE\n```"
)
_RECOVER_OUTPUT_NO_TRAILING_NL = (
    "直しました\n```ghdag\nstatus: ok\ncode: BRUSHUP_DONE\n```"
)


def _make_proc(returncode: int, stdout: str, *, stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    proc.engine_used = "cursor"
    proc.failure_class = None
    return proc


def test_guarded_success_stdout_has_only_engine_block(capsys) -> None:
    """Refs #8896 AC1 — guarded success: stdout is one engine reply block, no LLM text."""
    from issuesmith.engine import _run_guarded_order

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(0, _LLM_SUCCESS_NO_TRAILING_NL),
        ):
            rc, _ = _run_guarded_order(
                "implementation",
                "fake.md",
                [],
                ["IMPL_DONE"],
                "IMPL_FAILED",
            )

    assert rc == 0
    out = capsys.readouterr().out
    assert "作業しました" not in out
    assert out.count("```ghdag") == 1
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "IMPL_DONE"


def test_guarded_llm_output_goes_to_stderr_with_newline(capsys) -> None:
    """Refs #8896 AC2 — LLM output on stderr, newline-terminated."""
    from issuesmith.engine import _run_guarded_order

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(0, _LLM_SUCCESS_NO_TRAILING_NL),
        ):
            _run_guarded_order(
                "implementation",
                "fake.md",
                [],
                ["IMPL_DONE"],
                "IMPL_FAILED",
            )

    err = capsys.readouterr().err
    assert _LLM_SUCCESS_NO_TRAILING_NL + "\n" in err


def test_guarded_return_value_is_llm_output() -> None:
    """Refs #8896 AC5 — return tuple still carries raw LLM stdout."""
    from issuesmith.engine import _run_guarded_order

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(0, _LLM_SUCCESS_NO_TRAILING_NL),
        ):
            _, stdout = _run_guarded_order(
                "implementation",
                "fake.md",
                [],
                ["IMPL_DONE"],
                "IMPL_FAILED",
            )

    assert stdout == _LLM_SUCCESS_NO_TRAILING_NL


def test_guarded_failure_stdout_has_only_engine_block(capsys) -> None:
    """Refs #8896 AC6 — guarded failure: no LLM text on stdout; failed block and REASON."""
    from issuesmith.engine import _run_guarded_order

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch(
            "issuesmith.engine._execute",
            return_value=_make_proc(1, "途中で止まりました"),
        ):
            rc, _ = _run_guarded_order(
                "implementation",
                "fake.md",
                [],
                ["IMPL_DONE"],
                "IMPL_FAILED",
            )

    assert rc == 1
    out = capsys.readouterr().out
    assert "途中で止まりました" not in out
    block = parse_reply_block(out)
    assert block is not None and block.status == "failed" and block.code == "IMPL"
    assert "REASON: role process exited with code 1" in out.splitlines()


def test_run_order_does_not_write_llm_output_to_stdout(capsys) -> None:
    """Refs #8896 AC4 — run_order keeps LLM text off stdout."""
    from issuesmith.engine import run_order

    with patch(
        "issuesmith.engine._execute",
        return_value=_make_proc(0, "本文です\n"),
    ):
        run_order(
            "implementation",
            "order",
            cwd=None,
            template="t.md",
        )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "本文です\n" in captured.err


def test_verified_recover_output_not_on_stdout(capsys) -> None:
    """Refs #8896 AC3 — recover LLM text on stderr; verify lines stay separate on stdout."""
    from issuesmith.engine import run_verified

    verify_results = [
        (1, "VERIFY_RECOVERY: UNRESOLVED\n"),
        (1, "VERIFY_RECOVERY: UNRESOLVED\n"),
        (0, ""),
    ]
    execute_results = [
        _make_proc(0, "設計しました\n"),
        _make_proc(0, _RECOVER_OUTPUT_NO_TRAILING_NL),
        _make_proc(0, _RECOVER_OUTPUT_NO_TRAILING_NL),
    ]

    def fake_execute(*_args, **_kwargs):
        return execute_results.pop(0)

    with patch("issuesmith.engine._render_template", return_value="order"):
        with patch("issuesmith.engine._execute", side_effect=fake_execute):
            with patch(
                "issuesmith.engine._run_verify_command",
                side_effect=verify_results,
            ):
                with patch("issuesmith.engine.resolve") as mock_resolve:
                    mock_resolve.return_value = MagicMock(
                        engine="cursor", model="m"
                    )
                    with patch("issuesmith.engine._record_task_metrics"):
                        rc = run_verified(
                            "design",
                            "order.md",
                            [],
                            ["BRUSHUP_DONE"],
                            "BRUSHUP_FAILED",
                            verify_cmd="true",
                            recover_template="recover.md",
                            max_loops=2,
                            emit_status="BRUSHUP_DONE",
                        )

    assert rc == 0
    out = capsys.readouterr().out
    assert "設計しました" not in out
    assert "直しました" not in out
    assert out.splitlines().count("VERIFY_RECOVERY: UNRESOLVED") == 2
    block = parse_reply_block(out)
    assert block is not None and block.status == "ok" and block.code == "BRUSHUP_DONE"
