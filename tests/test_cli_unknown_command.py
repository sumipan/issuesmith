"""Near-miss hints for unknown issuesmith commands. refs #9246."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    ("argv", "expected_hint"),
    [
        (
            ["status"],
            "hint: did you mean: issuesmith queue status or issuesmith milestone status <parent>",
        ),
        (
            ["andon", "show"],
            "hint: did you mean: issuesmith andon list",
        ),
        (
            ["andon", "status"],
            "hint: did you mean: issuesmith andon list",
        ),
        (
            ["engine", "status"],
            "hint: did you mean: issuesmith engine show",
        ),
    ],
)
def test_logged_mistakes_get_did_you_mean_hint(capsys, argv: list[str], expected_hint: str) -> None:
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert lines[0].startswith("error[UNKNOWN_COMMAND]:")
    assert expected_hint in lines


def test_deps_issue_number_suggests_check_subcommand(capsys) -> None:
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["deps", "123"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "hint: did you mean: issuesmith deps check 123" in err


def test_close_spelling_top_level_suggests_queue(capsys) -> None:
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["quue", "status"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "hint: did you mean: issuesmith queue" in err


def test_unrelated_top_level_keeps_commands_hint(capsys) -> None:
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["zzzz"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert any(ln.startswith("hint: commands: ") for ln in err.splitlines())


def test_unrelated_subcommand_keeps_usage_hint(capsys) -> None:
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["andon", "zzzz"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert any(ln.startswith("hint: usage: issuesmith andon") for ln in err.splitlines())
