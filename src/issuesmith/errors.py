"""Shared exception base for issuesmith runtime failures."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ghdag import GhdagError

from issuesmith.cli_errors import ERROR_EXIT


class IssuesmithError(GhdagError):
    """Failure with a CLI error code from :data:`ERROR_EXIT`."""

    code = "FAILED"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        resolved = code if code is not None else type(self).code
        if resolved not in ERROR_EXIT:
            raise ValueError(f"unknown error code: {resolved!r}")
        super().__init__(message, code=resolved, hint=hint)
        self.exit_code = ERROR_EXIT[resolved]

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "exit_code": self.exit_code,
        }


class InvalidValueError(IssuesmithError, ValueError):
    """User-facing input or CLI argument error."""

    code = "INVALID_VALUE"


def read_user_text(
    path: str | Path,
    *,
    what: str,
    missing_hint: str | None = None,
    error: Callable[..., IssuesmithError] = IssuesmithError,
) -> str:
    """Read a user-supplied UTF-8 file; raise ``error`` with a hint on failure."""
    shown = str(path)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError as exc:
        raise error(
            f"{what} {shown!r} does not exist",
            hint=missing_hint or "check the path",
            code="NOT_FOUND",
        ) from exc
    except IsADirectoryError as exc:
        raise error(
            f"cannot read {what} {shown!r}: {exc.strerror}",
            hint="pass a file, not a directory",
        ) from exc
    except PermissionError as exc:
        raise error(
            f"cannot read {what} {shown!r}: {exc.strerror}",
            hint="make the file readable by this user",
        ) from exc
    except OSError as exc:
        raise error(
            f"cannot read {what} {shown!r}: {exc.strerror}",
            hint="check the path",
        ) from exc
    except UnicodeDecodeError as exc:
        raise error(
            f"{what} {shown!r} is not valid UTF-8 (byte {exc.start})",
            hint="save the file as UTF-8",
        ) from exc
