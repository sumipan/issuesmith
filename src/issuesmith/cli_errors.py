"""Shared CLI usage-error contract for issuesmith command modules."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import difflib
import json
import re
import sys
from collections.abc import Iterator, Sequence
from typing import Any, NoReturn


def _mistake_key(prog: str, word: str) -> str:
    return f"{prog} {word}"


def _common_mistakes() -> dict[str, tuple[str, ...]]:
    andon = "andon"
    return {
        _mistake_key("issuesmith", "status"): (
            "issuesmith queue status",
            "issuesmith milestone status <parent>",
        ),
        _mistake_key(f"issuesmith {andon}", "show"): ("issuesmith andon list",),
        _mistake_key(f"issuesmith {andon}", "status"): ("issuesmith andon list",),
        _mistake_key("issuesmith engine", "status"): ("issuesmith engine show",),
        _mistake_key("issuesmith queue", "reset"): (
            "issuesmith queue unblock",
            "issuesmith labels reset <issue>",
        ),
    }


_COMMON_MISTAKES: dict[str, tuple[str, ...]] = _common_mistakes()

_INVALID_CHOICE_RE = re.compile(r"invalid choice: '([^']*)'")


def unknown_command_hint(prog: str, word: str, choices: Sequence[str]) -> str | None:
    key = f"{prog} {word}"
    if key in _COMMON_MISTAKES:
        candidates = _COMMON_MISTAKES[key]
    elif word.isdigit() and len(choices) == 1:
        candidates = (f"{prog} {choices[0]} {word}",)
    else:
        matches = difflib.get_close_matches(word, list(choices), n=2, cutoff=0.6)
        if not matches:
            return None
        candidates = tuple(f"{prog} {match}" for match in matches)
    if len(candidates) == 1:
        return f"did you mean: {candidates[0]}"
    return f"did you mean: {candidates[0]} or {candidates[1]}"


def _extract_invalid_choice_word(message: str) -> str | None:
    match = _INVALID_CHOICE_RE.search(message)
    return match.group(1) if match else None


def _subparser_choice_names(parser: argparse.ArgumentParser) -> list[str] | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return sorted(action.choices or [])
    return None

ERROR_EXIT: dict[str, int] = {
    "UNKNOWN_COMMAND": 2,
    "UNKNOWN_ARGUMENT": 2,
    "MISSING_ARGUMENT": 2,
    "INVALID_VALUE": 2,
    "NOT_FOUND": 1,
    "CONFIG_ERROR": 1,
    "CONFIG_UNKNOWN_GATE": 1,
    "CONFIG_UNKNOWN_KEY": 1,
    "FAILED": 1,
    "CONFLICT": 1,
    "READ_ONLY": 1,
}


_RAISE_FAILURES: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "issuesmith_raise_failures", default=False
)


_JSON_ARG_ERRORS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "issuesmith_json_arg_errors", default=False
)


@contextlib.contextmanager
def raise_failures() -> Iterator[None]:
    """Make :func:`fail` raise :class:`IssuesmithError` instead of printing."""
    token = _RAISE_FAILURES.set(True)
    try:
        yield
    finally:
        _RAISE_FAILURES.reset(token)


def fail(
    code: str,
    message: str,
    hint: str | None = None,
    *,
    output_json: bool = False,
) -> int:
    if _RAISE_FAILURES.get():
        from issuesmith.errors import IssuesmithError

        raise IssuesmithError(message, code=code, hint=hint)
    rc = ERROR_EXIT.get(code, 1)
    if output_json:
        print(
            json.dumps(
                {"error": {"code": code, "message": message, "hint": hint}},
                ensure_ascii=False,
            )
        )
        return rc
    print(f"error[{code}]: {message}", file=sys.stderr)
    if hint:
        print(f"hint: {hint}", file=sys.stderr)
    return rc


def _classify_error(message: str, subcommand_dests: frozenset[str]) -> str:
    lower = message.lower()
    if "unrecognized arguments" in lower or "unrecognized option" in lower:
        return "UNKNOWN_ARGUMENT"
    if "the following arguments are required" in lower or "required:" in lower:
        return "MISSING_ARGUMENT"
    for dest in subcommand_dests:
        if message.startswith(f"argument {dest}:") and "invalid choice" in lower:
            return "UNKNOWN_COMMAND"
    if message.startswith("invalid choice:"):
        return "UNKNOWN_COMMAND"
    if "invalid int value" in lower or "invalid choice" in lower:
        return "INVALID_VALUE"
    return "INVALID_VALUE"


class ContractParser(argparse.ArgumentParser):
    def __init__(
        self, *args: Any, command: str = "", json_errors: bool = False, **kwargs: Any
    ) -> None:
        self._subcommand_dests: set[str] = set()
        self._json_errors = json_errors
        if "prog" not in kwargs and command:
            kwargs["prog"] = f"issuesmith {command}"
        super().__init__(*args, **kwargs)

    def add_subparsers(self, *args: Any, **kwargs: Any) -> argparse._SubParsersAction[Any]:
        dest = kwargs.get("dest")
        if dest:
            self._subcommand_dests.add(str(dest))
        kwargs.setdefault("parser_class", type(self))
        action = super().add_subparsers(*args, **kwargs)
        return action

    @contextlib.contextmanager
    def _json_arg_errors(self, args: Sequence[str]) -> Iterator[None]:
        if not (self._json_errors and "--json" in args):
            yield
            return
        token = _JSON_ARG_ERRORS.set(True)
        try:
            yield
        finally:
            _JSON_ARG_ERRORS.reset(token)

    def parse_known_args(  # type: ignore[override]
        self, args: Sequence[str] | None = None, namespace: Any = None
    ) -> Any:
        resolved = sys.argv[1:] if args is None else list(args)
        with self._json_arg_errors(resolved):
            return super().parse_known_args(resolved, namespace)

    def parse_args(  # type: ignore[override]
        self, args: Sequence[str] | None = None, namespace: Any = None
    ) -> Any:
        # "unrecognized arguments" is reported by parse_args after parse_known_args returns.
        resolved = sys.argv[1:] if args is None else list(args)
        with self._json_arg_errors(resolved):
            return super().parse_args(resolved, namespace)

    def error(self, message: str) -> NoReturn:  # noqa: ARG002 — argparse API
        code = _classify_error(message, frozenset(self._subcommand_dests))
        hint: str | None = self.format_usage()
        if code == "UNKNOWN_COMMAND":
            word = _extract_invalid_choice_word(message)
            choices = _subparser_choice_names(self)
            if word is not None and choices:
                near = unknown_command_hint(self.prog or "issuesmith", word, choices)
                if near is not None:
                    hint = near
        rc = fail(code, message, hint, output_json=_JSON_ARG_ERRORS.get())
        raise SystemExit(rc)
