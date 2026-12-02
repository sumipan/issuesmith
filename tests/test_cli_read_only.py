"""Refs sumipan/issuesmith#8402 — CLI read-only mode (ISSUESMITH_READ_ONLY)."""

from __future__ import annotations

import pytest

from issuesmith import cli


def test_dispatch_rejected_in_read_only(monkeypatch, capsys) -> None:
    """Refs #8402 AC1."""
    called: list[list[str]] = []

    def _dispatch(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, "dispatch", _dispatch)
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["dispatch", "verify", "issue_number=1"])
    assert exc_info.value.code != 0
    assert not called
    err = capsys.readouterr().err
    assert "error[READ_ONLY]:" in err
    assert "dispatch verify" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["resume", "issue_number=1"],
        ["queue", "enqueue", "issue_number=1"],
        ["andon", "answer", "andon-id", "resume"],
        ["lanes", "check", "--apply"],
        ["context", "issue_number=1"],
    ],
)
def test_state_changing_commands_rejected(
    monkeypatch, capsys, argv: list[str]
) -> None:
    """Refs #8402 AC2."""
    cmd = argv[0]
    called: list[list[str]] = []

    def _handler(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, cmd, _handler)
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code != 0
    assert not called


@pytest.mark.parametrize(
    "argv",
    [
        ["andon", "list"],
        ["queue", "status"],
        ["config", "show"],
        ["deps", "check", "1"],
        ["gh", "issue", "view", "1"],
    ],
)
def test_read_only_commands_pass_through(monkeypatch, argv: list[str]) -> None:
    """Refs #8402 AC3."""
    cmd = argv[0]
    called: list[list[str]] = []

    def _handler(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, cmd, _handler)
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code == 0
    assert called == [argv[1:]]


@pytest.mark.parametrize(
    "argv",
    [
        ["gh", "issue", "edit", "1", "--body", "x"],
        ["gh", "api", "repos/o/r"],
    ],
)
def test_gh_write_and_api_rejected(monkeypatch, capsys, argv: list[str]) -> None:
    """Refs #8402 AC4."""
    called: list[list[str]] = []

    def _gh(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, "gh", _gh)
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code != 0
    assert not called
    assert "error[READ_ONLY]:" in capsys.readouterr().err


def test_help_passes_in_read_only(monkeypatch, capsys) -> None:
    """Refs #8402 AC5."""
    called: list[list[str]] = []

    def _andon(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, "andon", _andon)
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])
    assert exc_info.value.code == 0
    assert called == []
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["andon", "--help"])
    assert exc_info.value.code == 0
    assert called == [["--help"]]


def test_without_env_dispatch_reaches_handler(monkeypatch) -> None:
    """Refs #8402 AC6."""
    called: list[list[str]] = []

    def _dispatch(rest: list[str]) -> int:
        called.append(rest)
        return 0

    monkeypatch.setitem(cli._HANDLERS, "dispatch", _dispatch)
    monkeypatch.delenv("ISSUESMITH_READ_ONLY", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["dispatch", "verify", "issue_number=1"])
    assert exc_info.value.code == 0
    assert called == [["verify", "issue_number=1"]]
