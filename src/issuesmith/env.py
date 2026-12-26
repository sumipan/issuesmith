"""Single place that names and reads the environment variables issuesmith uses.

This module imports only the standard library so that any issuesmith module can
import it without an import cycle.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

CONFIG = "ISSUESMITH_CONFIG"
CALLER_STEP = "ISSUESMITH_CALLER_STEP"
READ_ONLY = "ISSUESMITH_READ_ONLY"
TIMEOUT_SEC = "ISSUESMITH_TIMEOUT_SEC"
REPAIR_ACTIVE = "ISSUESMITH_REPAIR_ACTIVE"
TASK_UUID = "GHDAG_TASK_UUID"
# Equal to ghdag.dag.ENV_ATTEMPT / ENV_REASON_PATH / ENV_PREVIOUS_RESULT (a test checks this).
REDO_ATTEMPT = "GHDAG_REDO_ATTEMPT"
REDO_REASON_PATH = "GHDAG_REDO_REASON_PATH"
REDO_PREVIOUS_RESULT = "GHDAG_REDO_PREVIOUS_RESULT"
# Only written by issuesmith for ghdag (during rehearse); never read.
ANDON_ID = "ISSUESMITH_ANDON_ID"
ANDON_ISSUE = "ISSUESMITH_ANDON_ISSUE"
FORGE = "GHDAG_FORGE"
FORGE_ROOT = "GHDAG_FORGE_ROOT"


@dataclass(frozen=True)
class EnvVar:
    name: str
    meaning: str


ENV_VARS: tuple[EnvVar, ...] = (
    EnvVar(CONFIG, "Path to issuesmith.yaml"),
    EnvVar(CALLER_STEP, "Step id of the running dispatch; read when reconciling the base branch"),
    EnvVar(READ_ONLY, "When non-empty, only read-only CLI fragments are allowed"),
    EnvVar(TIMEOUT_SEC, "LLM run timeout used when the engine state has no timeout_sec"),
    EnvVar(REPAIR_ACTIVE, "Set during a repair run to stop nested repairs"),
    EnvVar(TASK_UUID, "Current DAG task UUID, recorded as parent_uuid"),
    EnvVar(REDO_ATTEMPT, "Redo attempt number, set by ghdag when a step is redone"),
    EnvVar(REDO_REASON_PATH, "Path to the redo reason file, set by ghdag"),
    EnvVar(REDO_PREVIOUS_RESULT, "Path to the previous attempt's result, set by ghdag"),
    EnvVar(ANDON_ID, "Andon id; set by issuesmith for the andon.on_raise command"),
    EnvVar(ANDON_ISSUE, "Issue number of the andon; set by issuesmith for the andon.on_raise command"),
)


def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def is_set(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``name`` is set to a non-blank value."""
    return bool(_environ(environ).get(name, "").strip())


def _stripped(name: str, environ: Mapping[str, str] | None) -> str:
    return _environ(environ).get(name, "").strip()


def config_path(environ: Mapping[str, str] | None = None) -> str | None:
    """Stripped ``ISSUESMITH_CONFIG``, or None when unset or blank."""
    return _stripped(CONFIG, environ) or None


def read_only(environ: Mapping[str, str] | None = None) -> bool:
    return bool(_stripped(READ_ONLY, environ))


def caller_step(environ: Mapping[str, str] | None = None) -> str:
    return _stripped(CALLER_STEP, environ)


def task_uuid(environ: Mapping[str, str] | None = None) -> str:
    return _stripped(TASK_UUID, environ)


def timeout_override(environ: Mapping[str, str] | None = None) -> str | None:
    """Raw ``ISSUESMITH_TIMEOUT_SEC``, or None when unset or empty."""
    return _environ(environ).get(TIMEOUT_SEC) or None


def repair_active(environ: Mapping[str, str] | None = None) -> bool:
    """True when ``ISSUESMITH_REPAIR_ACTIVE`` is set to any non-empty value."""
    return bool(_environ(environ).get(REPAIR_ACTIVE))


def redo_attempt(environ: Mapping[str, str] | None = None) -> str | None:
    return _environ(environ).get(REDO_ATTEMPT) or None


def redo_reason_path(environ: Mapping[str, str] | None = None) -> str | None:
    return _environ(environ).get(REDO_REASON_PATH) or None


def redo_previous_result(environ: Mapping[str, str] | None = None) -> str | None:
    return _environ(environ).get(REDO_PREVIOUS_RESULT) or None


def andon_hook_env(
    andon_id: str, issue: int, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Copy of the environment with the andon variables added, for ``andon.on_raise``."""
    out = dict(_environ(environ))
    out[ANDON_ID] = andon_id
    out[ANDON_ISSUE] = str(issue)
    return out


def config_child_env(
    config_path: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Copy of the environment with ``ISSUESMITH_CONFIG`` set to ``config_path``."""
    out = dict(_environ(environ))
    out[CONFIG] = str(config_path)
    return out


@contextmanager
def scoped(values: Mapping[str, str | None]) -> Iterator[None]:
    """Set ``values`` in the process environment (``None`` removes) and restore on exit."""
    saved = {name: os.environ.get(name) for name in values}
    try:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield
    finally:
        for name, prior in saved.items():
            if prior is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = prior


@contextmanager
def snapshot() -> Iterator[None]:
    """Copy the process environment on entry; on exit drop added keys and restore changed ones."""
    saved = os.environ.copy()
    try:
        yield
    finally:
        for name in set(os.environ) - set(saved):
            del os.environ[name]
        for name, value in saved.items():
            if os.environ.get(name) != value:
                os.environ[name] = value
