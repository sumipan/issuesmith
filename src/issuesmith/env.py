"""Single place that names and reads the environment variables issuesmith uses.

This module imports only the standard library so that any issuesmith module can
import it without an import cycle.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

CONFIG = "ISSUESMITH_CONFIG"
CALLER_STEP = "ISSUESMITH_CALLER_STEP"
READ_ONLY = "ISSUESMITH_READ_ONLY"
TIMEOUT_SEC = "ISSUESMITH_TIMEOUT_SEC"
REPAIR_ACTIVE = "ISSUESMITH_REPAIR_ACTIVE"
TASK_UUID = "GHDAG_TASK_UUID"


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
