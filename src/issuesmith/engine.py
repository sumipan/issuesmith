#!/usr/bin/env python3
"""Switch and run issuesmith LLM roles.

Two independent roles are supported:

* design: Claude Code or Codex CLI
* implementation: Claude Code or Cursor Agent CLI

All LLM steps resolve their role at execution time through the ``run`` command.
Operational selections live under ``.pipeline-state`` and never rewrite the
tracked workflow definition.
"""

from __future__ import annotations

import argparse
import contextvars
import io
import json
import os
import re
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, TextIO

from ghdag.config import resolve_settings
from ghdag.dag import (
    PIPELINE_REPLY_BLOCK_FAILED,
    REPLY_BLOCK_INFO,
    ReplyBlockError,
    pipeline_status_from_reply_block,
    split_reply_block,
)
from ghdag.forge import get_forge
from ghdag.io import atomic_write_text, file_lock
from ghdag.llm import (
    DANGEROUS_FULL_ACCESS,
    ENGINE_SPECS,
    Permission,
    call,
    load_engine_models,
)
from ghdag.metrics import FailureClass, MetricsRecorder, TaskMetrics
from ghdag.quota import QuotaGate, task_quota
from ruamel.yaml import YAML

from issuesmith import env as env_vars
from issuesmith.andon import AndonRecord, redesign_options
from issuesmith.andon import raise_step_andon as _raise_andon
from issuesmith.config import REPAIR_STEP_ID, ConfigError, current_config_path, get_config
from issuesmith.contract import RetryReason, RetrySignal
from issuesmith.engine_route import build_route
from issuesmith.errors import InvalidValueError, IssuesmithError, read_user_text
from issuesmith.gate_registry import Violation
from issuesmith.gates.worktree import WIP_TRAILER, count_commits_excluding_wip
from issuesmith.target_checks import (
    TargetChecksError,
    TargetSetupError,
    child_env,
    ensure_setup,
)


def _active_config_data() -> dict[str, Any]:
    resolved = current_config_path()
    yaml = YAML(typ="safe")
    with resolved.open(encoding="utf-8") as stream:
        data = yaml.load(stream)
    return data if isinstance(data, dict) else {}


def _configured_engine_roles() -> frozenset[str] | None:
    """Return explicitly configured roles, or None for package defaults."""
    engines = _active_config_data().get("engines")
    if not isinstance(engines, dict) or not engines:
        return None
    return frozenset(
        str(role) for role, value in engines.items() if isinstance(value, dict)
    )


# ``design`` keeps the tokens because its order reads and edits the Issue.
_ROLES_WITHOUT_GITHUB_ENV = frozenset({"implementation", "review"})

_LLM_GITHUB_ENV_DENY = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_REPOSITORIES",
    "GITHUB_REPOSITORY",
)

_ENGINE_TRANSIENT_PAUSE_SEC = 600
_GUARDED_TRANSIENT_MAX = 3


def _without_env(names: Iterable[str]) -> AbstractContextManager[None]:
    """Temporarily remove env vars; restore only those that were present on entry."""
    return env_vars.scoped({name: None for name in names})


def _with_env(values: Mapping[str, str] | None) -> AbstractContextManager[None]:
    """Temporarily set env vars; restore prior values on exit."""
    return env_vars.scoped(values or {})


class _EngineSignaled(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        try:
            self.signame = signal.Signals(signum).name
        except (ValueError, AttributeError):
            self.signame = str(signum)


_RUNTIME_STATE_PATH_KEYS = (
    "queue",
    "queue_state",
    "queue_lock",
    "night_state",
    "exec_jsonl",
    "done_dir",
    "quota_state",
    "metrics",
    "engine_state",
)

_PATH_ENV = "".join(("P", "ATH"))


def _wip_exclude_dirs() -> tuple[str, ...]:
    cfg = get_config()
    root = cfg.root.resolve()
    tops: set[str] = set()
    for key in _RUNTIME_STATE_PATH_KEYS:
        rel_path: Path = getattr(cfg.paths, key)
        try:
            rel = rel_path.resolve().relative_to(root)
        except ValueError:
            continue
        if rel.parts:
            tops.add(rel.parts[0])
    return tuple(sorted(tops))


def _try_wip_commit(worktree: Path, reason: str) -> None:
    """Best-effort WIP commit in ``worktree`` after an interrupted implementation."""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0:
        print(
            "[issuesmith-engine] wip commit skipped: not a git worktree",
            file=sys.stderr,
        )
        return
    if not (status.stdout or "").strip():
        return
    add_cmd = ["git", "add", "-A", "--", "."]
    for directory in _wip_exclude_dirs():
        add_cmd.append(f":(exclude){directory}")
    subprocess.run(add_cmd, cwd=worktree, capture_output=True, text=True, check=False)
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=worktree,
        check=False,
    )
    if staged.returncode == 0:
        return
    body = (
        f"wip: preserved from interrupted implementation ({reason})\n\n"
        f"{WIP_TRAILER}\n"
    )
    commit = subprocess.run(
        [
            "git",
            "-c",
            "user.name=issuesmith",
            "-c",
            "user.email=issuesmith@localhost",
            "commit",
            "--no-verify",
            "-m",
            body,
        ],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode != 0:
        tail = (commit.stderr or commit.stdout or "").strip()[-500:]
        print(f"[issuesmith-engine] wip commit failed: {tail}", file=sys.stderr)
        return
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if sha.returncode == 0:
        print(
            f"[issuesmith-engine] wip commit {sha.stdout.strip()} ({reason})",
            file=sys.stderr,
        )


def _wip_reason_retry(reason: RetryReason) -> str:
    return f"retry {reason.value.lower()}"


@contextmanager
def _engine_signal_guard() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _handler(signum: int, _frame: object) -> None:
        raise _EngineSignaled(signum)

    old_term = signal.signal(signal.SIGTERM, _handler)
    old_int = signal.signal(signal.SIGINT, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


@contextmanager
def _engine_child_env(role: str, bin_dirs: tuple[Path, ...]) -> Iterator[None]:
    values: dict[str, str | None] = {}
    values[env_vars.CONFIG] = str(current_config_path())
    # A copy that builds the child environment; the scoped write below applies it.
    target = child_env(os.environ, bin_dirs)
    for key in (_PATH_ENV, "VIRTUAL_ENV"):
        values[key] = target.get(key)
    github_ctx = (
        _without_env(_LLM_GITHUB_ENV_DENY)
        if role in _ROLES_WITHOUT_GITHUB_ENV
        else nullcontext()
    )
    with env_vars.scoped(values), github_ctx:
        yield


_scripted_replies: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "issuesmith_scripted_replies",
    default=None,
)


@contextmanager
def scripted_replies(replies: Mapping[str, str]) -> Iterator[None]:
    """Supply deterministic LLM stdout for matching role/template keys (internal)."""
    token = _scripted_replies.set(dict(replies))
    try:
        yield
    finally:
        _scripted_replies.reset(token)


def _scripted_reply_for(role: str, template: str | None) -> str | None:
    if not template:
        return None
    mapping = _scripted_replies.get()
    if mapping is None:
        return None
    return mapping.get(f"{role}:{Path(template).name}")


class _EngineProcess(subprocess.CompletedProcess[str]):
    """CompletedProcess plus failure_class for guarded-order diagnostics."""

    def __init__(
        self,
        *,
        failure_class: str | None,
        engine_used: str | None = None,
        model_used: str | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.failure_class = failure_class
        self.engine_used = engine_used
        self.model_used = model_used


# Permission for the claude attempt. codex / cursor do not take stream output, so
# each attempt on those engines uses the plain full-access preset instead.
_ISSUESMITH_PERMISSION = Permission(
    permission_mode="bypassPermissions",
    output_format="text",
    stream=True,
)
_PERMISSION_OVERRIDES: dict[str, Permission] = {
    "codex": DANGEROUS_FULL_ACCESS,
    "cursor": DANGEROUS_FULL_ACCESS,
}

def _role_in_config(role: str) -> bool:
    roles = _configured_engine_roles()
    return roles is None or role in roles


def _heavy_routes() -> dict[str, tuple[tuple[str, str], ...]]:
    return {
        role: role_cfg.heavy
        for role, role_cfg in get_config().engines.items()
        if _role_in_config(role)
    }


def _light_routes() -> dict[str, tuple[tuple[str, str], ...] | None]:
    return {
        role: role_cfg.light
        for role, role_cfg in get_config().engines.items()
        if _role_in_config(role)
    }


def _role_engines() -> dict[str, tuple[str, ...]]:
    return {
        role: tuple(engine for engine, _ in routes)
        for role, routes in _heavy_routes().items()
    }


def _default_timeouts() -> dict[str, float]:
    return {
        role: float(role_cfg.timeout_sec)
        for role, role_cfg in get_config().engines.items()
        if _role_in_config(role)
    }


_LAZY_SETTINGS: dict[str, Callable[[Any], Any]] = {
    "REPO_ROOT": lambda c: c.root,
    "WORKFLOW_FILE": lambda c: c.paths.workflow,
    "STATE_FILE": lambda c: c.paths.engine_state,
    # jobs/metrics.jsonl is JSONL with the same schema as ghdag MetricsRecorder.
    "METRICS_FILE": lambda c: c.paths.metrics,
    "QUOTA_STATE_PATH": lambda c: c.paths.quota_state,
    "_GUARDED_TRANSIENT_STATE_FILE": lambda c: c.paths.quota_state.with_name(
        "engine-transient-retries.json"
    ),
    "HEAVY_ROUTES": lambda c: _heavy_routes(),
    "LIGHT_ROUTES": lambda c: _light_routes(),
    "ROLE_ENGINES": lambda c: _role_engines(),
    "DEFAULT_TIMEOUTS": lambda c: _default_timeouts(),
}


def __getattr__(name: str) -> Any:
    try:
        resolver = _LAZY_SETTINGS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return resolver(get_config())


def _setting(name: str) -> Any:
    return _LAZY_SETTINGS[name](get_config())


TIERS = frozenset({"light", "heavy"})


def _module_declared_step_ids() -> frozenset[str]:
    """Step ids with a declared ``steps.<id>.module`` (config-driven shell steps)."""
    steps = get_config().steps
    return frozenset(sid for sid, step in steps.items() if step.module)


# Rate-limit pause lifetime; written as resume_at so the pause auto-releases.
_DEFAULT_PAUSE_TTL_SEC = 3600

# Host-side workaround until ghdag classify_common_failure has RATE_LIMIT.
_RATE_LIMIT_EVIDENCE_MAX_LEN = 200
_RATE_LIMIT_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"resource_exhausted", re.IGNORECASE),
    re.compile(r"quota exceeded", re.IGNORECASE),
    re.compile(r"ratelimit", re.IGNORECASE),
    re.compile(r"rate[\s_\-]+limit", re.IGNORECASE),
)
_RATE_LIMIT_429 = re.compile(r"\b429\b")
_RATE_LIMIT_429_CONTEXT = re.compile(
    r"\b(?:http|status|error)\b|too many requests",
    re.IGNORECASE,
)

# Failure stderr diagnostic limits (#4239); tail-truncate by line count and bytes.
_FAILURE_STDERR_MAX_LINES = 40
_FAILURE_STDERR_MAX_BYTES = 4096

def _rate_limit_line_matches(line: str) -> bool:
    for pattern in _RATE_LIMIT_LINE_PATTERNS:
        if pattern.search(line):
            return True
    if _RATE_LIMIT_429.search(line) and _RATE_LIMIT_429_CONTEXT.search(line):
        return True
    return False


def _normalize_rate_limit_evidence(line: str) -> str:
    return re.sub(r"\s+", " ", line.strip())[:_RATE_LIMIT_EVIDENCE_MAX_LEN]


def _rate_limit_evidence(text: str) -> str | None:
    """Return normalized evidence from the first matching stderr line, or None."""
    if not text:
        return None
    for line in text.splitlines():
        if not _rate_limit_line_matches(line):
            continue
        normalized = _normalize_rate_limit_evidence(line)
        if normalized:
            return normalized
    return None


def _truncate_failure_stderr(stderr: str) -> str:
    """Keep the tail of stderr for failure diagnostics (#4239)."""
    if not stderr:
        return ""
    lines = stderr.splitlines()
    if len(lines) > _FAILURE_STDERR_MAX_LINES:
        stderr = "\n".join(lines[-_FAILURE_STDERR_MAX_LINES :])
    encoded = stderr.encode("utf-8", errors="replace")
    if len(encoded) > _FAILURE_STDERR_MAX_BYTES:
        stderr = encoded[-_FAILURE_STDERR_MAX_BYTES :].decode("utf-8", errors="replace")
    return stderr


@dataclass(frozen=True)
class RoleSelection:
    engine: str
    model: str


def _yaml_loader() -> YAML:
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def _heavy_model_for(role: str, engine: str) -> str:
    for eng, model in _setting("HEAVY_ROUTES")[role]:
        if eng == engine:
            return model
    raise KeyError(f"no heavy route entry for {role!r} engine {engine!r}")


def _default_state() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for role in _setting("ROLE_ENGINES"):
        eng, mod = _setting("HEAVY_ROUTES")[role][0]
        result[role] = {"engine": eng, "model": mod}
    return result


def _state_source_label(state_path: Path | None) -> str:
    if state_path is None:
        return "default"
    return f"paths.engine_state:{state_path}"


_ENGINE_STATE_HINT = (
    "fix the engine state file (paths.engine_state) or rewrite the role with: "
    "issuesmith engine switch <role> <engine>"
)
_WORKFLOW_FILE_HINT = "fix the workflow file (paths.workflow); it must be a YAML mapping"


def _validate_state(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ConfigError("engine state must be a mapping", hint=_ENGINE_STATE_HINT)

    normalized: dict[str, dict[str, Any]] = {}
    defaults = _default_state()
    for role, allowed_engines in _setting("ROLE_ENGINES").items():
        if role not in data:
            normalized[role] = dict(defaults[role])
            continue
        value = data[role]
        if not isinstance(value, dict):
            raise ConfigError(
                f"missing role configuration: {role}",
                hint=_ENGINE_STATE_HINT,
            )
        engine = value.get("engine")
        model = value.get("model")
        if engine not in allowed_engines:
            allowed = ", ".join(sorted(allowed_engines))
            raise ConfigError(
                f"{role} engine must be one of: {allowed}",
                hint=_ENGINE_STATE_HINT,
            )
        if not isinstance(model, str) or not model.strip():
            raise ConfigError(
                f"{role} model must be a non-empty string",
                hint=_ENGINE_STATE_HINT,
            )
        normalized[role] = {"engine": engine, "model": model.strip()}
        timeout = value.get("timeout_sec")
        if timeout is not None:
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
                raise ConfigError(
                    f"{role} timeout_sec must be a positive number",
                    hint=_ENGINE_STATE_HINT,
                )
            normalized[role]["timeout_sec"] = timeout
        light_model = value.get("light_model")
        if light_model is not None:
            if not isinstance(light_model, str) or not light_model.strip():
                raise ConfigError(
                    f"{role} light_model must be a non-empty string",
                    hint=_ENGINE_STATE_HINT,
                )
            normalized[role]["light_model"] = light_model.strip()
    return normalized


def _resolve_state_path() -> Path | None:
    state_file = _setting("STATE_FILE")
    return state_file if state_file.exists() else None


_OLD_STATE_FILE_NAME = ".issuesmith-engine"


def _reject_old_state_file() -> None:
    old_path = get_config().root / _OLD_STATE_FILE_NAME
    if old_path.exists():
        raise ConfigError(
            f"{old_path.resolve()}: this engine state file is no longer read; "
            f"engine state lives at paths.engine_state ({_setting('STATE_FILE')})",
            hint=(
                "note the roles set in the old file, delete it, then set each role "
                "again with: issuesmith engine switch <role> <engine> [--model M]"
            ),
        )


def load_state() -> dict[str, dict[str, Any]]:
    _reject_old_state_file()
    state_path = _resolve_state_path()
    if state_path is None:
        return _default_state()
    yaml = _yaml_loader()
    with state_path.open(encoding="utf-8") as stream:
        data = yaml.load(stream)
    return _validate_state(data)


def state_source_label() -> str:
    """Human-readable origin of the effective engine state (for ``engine show``)."""
    return _state_source_label(_resolve_state_path())


def resolve(role: str, tier: str | None = None) -> RoleSelection:
    """Resolve the engine/model of a role (``route(role, tier)[0]``)."""
    if tier is not None and tier not in TIERS:
        raise ValueError(f"tier must be one of: {', '.join(sorted(TIERS))}")
    head = route(role, tier)[0]
    if tier == "light":
        state = load_state()
        selected = state[role]
        engine = str(selected["engine"])
        light_model, source = _effective_light_model(selected, role, engine)
        if light_model and head.engine == engine and head.model != light_model:
            if not _model_allowed(engine, light_model):
                _apply_light_or_fallback(
                    role=role,
                    engine=engine,
                    heavy_model=str(selected["model"]),
                    light_model=light_model,
                    source=source,
                )
    return head


def route(role: str, tier: str | None = None) -> tuple[RoleSelection, ...]:
    """Return the ordered (engine, model) route for a role.

    Pause state is not consulted (``paused=()``); ``route(role, tier)[0]``
    equals ``resolve(role, tier)``.
    """
    if tier is not None and tier not in TIERS:
        raise ValueError(f"tier must be one of: {', '.join(sorted(TIERS))}")
    state = load_state()
    selected = state[role]
    selection = RoleSelection(engine=selected["engine"], model=selected["model"])
    pairs = _build_role_route(role, selection, tier, ())
    return tuple(RoleSelection(engine=eng, model=mod) for eng, mod in pairs)


def _build_role_route(
    role: str,
    selection: RoleSelection,
    tier: str | None,
    paused: Collection[str],
) -> list[tuple[str, str]]:
    state = load_state()
    # state light_model belongs to the state engine; do not apply it to another engine
    # (light-route head differing from the state engine, or an ``engine=`` override).
    from_state = (
        state[role].get("light_model")
        if str(state[role].get("engine")) == selection.engine
        else None
    )
    selected_light = str(from_state).strip() if from_state else None
    return build_route(
        heavy=_setting("HEAVY_ROUTES")[role],
        light=_setting("LIGHT_ROUTES")[role],
        selected_engine=selection.engine,
        selected_model=selection.model,
        selected_light_model=selected_light,
        tier=tier,
        paused=paused,
        model_allowed=_model_allowed if tier == "light" else lambda _e, _m: True,
    )


def _paused_engines(role: str, *snapshots: Any) -> frozenset[str]:
    return frozenset(
        engine
        for engine in _setting("ROLE_ENGINES")[role]
        if _engine_paused(engine, *snapshots)
    )


def _effective_light_model(
    selected: dict[str, Any], role: str, engine: str
) -> tuple[str | None, str]:
    """Return (light model, source). source is "state" or "config default"."""
    from_state = selected.get("light_model")
    if from_state:
        return str(from_state), "state"
    light_route = _setting("LIGHT_ROUTES").get(role)
    if light_route:
        for eng, model in light_route:
            if eng == engine:
                return model, "config default"
    return None, ""


def _model_allowed(engine: str, model: str) -> bool:
    """Skip the check and allow when the allowlist cannot be read."""
    allowed = _allowed_models(engine)
    return allowed is None or model in allowed


def _apply_light_or_fallback(
    *,
    role: str,
    engine: str,
    heavy_model: str,
    light_model: str | None,
    source: str,
) -> str:
    """Use light when usable, else fall back to heavy (before the LLM call)."""
    if not light_model:
        print(
            f"[issuesmith-engine] no light model for role={role} "
            f"engine={engine}; falling back to {heavy_model}",
            file=sys.stderr,
        )
        return heavy_model
    if not _model_allowed(engine, light_model):
        # The light tier is an optimization, not a requirement. Rather than starting a
        # non-allowlisted model and stopping the pipeline with EngineModelError, fall
        # back to heavy and continue (2026-09-09, prevents #2968 / #2986 / #2981).
        print(
            f"[issuesmith-engine] light model {light_model!r} ({source}) is not in "
            f"the ghdag model allowlist (.ghdag/models.yml) for engine={engine}; "
            f"falling back to {heavy_model}",
            file=sys.stderr,
        )
        return heavy_model
    return light_model


def light_allowlist_status(role: str) -> tuple[bool, str | None]:
    """Allowlist check of the effective light model. Returns (allowlist_valid, reason)."""
    state = load_state()
    selected = state[role]
    engine = str(selected["engine"])
    light_model, source = _effective_light_model(selected, role, engine)
    if not light_model:
        return True, None
    if _model_allowed(engine, light_model):
        return True, None
    reason = (
        f"light model {light_model!r} ({source}) is not in "
        f"the ghdag model allowlist (.ghdag/models.yml) for engine={engine}"
    )
    return False, reason


def light_model_errors(state: dict[str, dict[str, Any]] | None = None) -> list[str]:
    """Check every configured light-route pair and state light_model overrides."""
    state = state if state is not None else load_state()
    errors: list[str] = []

    for role, light_route in sorted(_setting("LIGHT_ROUTES").items()):
        if not light_route:
            continue
        for eng, model in light_route:
            if _model_allowed(eng, model):
                continue
            yaml_key = f"engines.{role}.light ({eng})"
            errors.append(
                f"{role}: light_model (config default) not in the ghdag model allowlist "
                f"(.ghdag/models.yml) for {eng}: {model}; "
                f"fix issuesmith.yaml `{yaml_key}` to an allowlisted model"
            )

    # state overrides (existing behavior kept)
    for role in _setting("ROLE_ENGINES"):
        selected = state[role]
        eng = str(selected["engine"])
        from_state = selected.get("light_model")
        if not from_state:
            continue
        if not _model_allowed(eng, str(from_state)):
            errors.append(
                f"{role}: light_model (state) not in the ghdag model allowlist "
                f"(.ghdag/models.yml) for {eng}: {from_state}"
            )
    return errors


def heavy_model_errors(state: dict[str, dict[str, Any]] | None = None) -> list[str]:
    """Check every heavy-route pair and the state model against the allowlist."""
    state = state if state is not None else load_state()
    errors: list[str] = []
    heavy_routes = _setting("HEAVY_ROUTES")
    has_state_file = _resolve_state_path() is not None
    for role in _setting("ROLE_ENGINES"):
        pairs = [(str(e), str(m)) for e, m in heavy_routes[role]]
        for eng, model in pairs:
            if _model_allowed(eng, model):
                continue
            errors.append(
                f"{role}: heavy model (config default) not in the ghdag model allowlist "
                f"(.ghdag/models.yml) for {eng}: {model}; "
                f"fix issuesmith.yaml `engines.{role}.heavy ({eng})` to an allowlisted model"
            )
        if not has_state_file:
            continue
        pair = (str(state[role]["engine"]), str(state[role]["model"]))
        if pair in pairs or _model_allowed(*pair):
            continue
        errors.append(
            f"{role}: heavy model (state) not in the ghdag model allowlist "
            f"(.ghdag/models.yml) for {pair[0]}: {pair[1]}; "
            f"rewrite it with: issuesmith engine switch {role} {pair[0]} "
            f"--model <allowlisted model>"
        )
    return errors


def _atomic_yaml_write(path: Path, data: Any) -> None:
    yaml = _yaml_loader()
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO()
    yaml.dump(data, buffer)
    atomic_write_text(path, buffer.getvalue())


def _iter_steps(workflow: dict[str, Any]):
    for handler_name, handler in (workflow.get("handlers") or {}).items():
        if not isinstance(handler, dict):
            continue
        for step in handler.get("steps") or []:
            if isinstance(step, dict) and "id" in step:
                yield handler_name, step


def _load_workflow() -> dict[str, Any]:
    yaml = _yaml_loader()
    with _setting("WORKFLOW_FILE").open(encoding="utf-8") as stream:
        data = yaml.load(stream)
    if not isinstance(data, dict):
        raise ConfigError(
            "issuesmith workflow must be a mapping",
            hint=_WORKFLOW_FILE_HINT,
        )
    return data


def switch_role(
    role: str, engine: str, model: str | None, light_model: str | None = None
) -> int:
    if engine not in _setting("ROLE_ENGINES")[role]:
        allowed = ", ".join(sorted(_setting("ROLE_ENGINES")[role]))
        raise InvalidValueError(
            f"{role} engine must be one of: {allowed}",
            hint=f"choose one of: {allowed}",
        )

    selected_model = model or _heavy_model_for(role, engine)
    state = load_state()
    previous = state[role]
    entry: dict[str, Any] = {"engine": engine, "model": selected_model}
    if "timeout_sec" in previous:
        entry["timeout_sec"] = previous["timeout_sec"]
    if light_model:
        entry["light_model"] = light_model
    elif previous.get("engine") == engine and "light_model" in previous:
        # Model names are engine-specific: drop light_model when the engine changes
        entry["light_model"] = previous["light_model"]
    state[role] = entry
    validated = _validate_state(state)

    _atomic_yaml_write(_setting("STATE_FILE"), validated)
    return 0


def _engine_command(engine: str) -> str | None:
    """CLI command ghdag starts for engine; None when the engine is not registered."""
    spec = ENGINE_SPECS.get(engine)
    return spec.cli if spec is not None else None


def _cursor_models(command: str) -> set[str]:
    proc = subprocess.run(
        [command, "--list-models"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"{command} --list-models failed: {detail}")
    models: set[str] = set()
    for line in proc.stdout.splitlines():
        if " - " in line:
            models.add(line.split(" - ", 1)[0].strip())
    return models


def _allowed_models(engine: str) -> set[str] | None:
    """Return the ghdag model allowlist for engine (resolved from the config root/.ghdag).

    None when unreadable (check skipped).
    """
    try:
        models_path = resolve_settings(_setting("REPO_ROOT")).llm_models
        if models_path is None:
            return None
        path = Path(models_path)
        if not path.is_file():
            return None
        data = load_engine_models(path)
    except Exception:
        return None
    models = data.get(engine)
    if not isinstance(models, list):
        return None
    return {str(model) for model in models}


def check_state() -> list[str]:
    errors: list[str] = []
    state = load_state()
    for role, engines in _setting("ROLE_ENGINES").items():
        seen_commands: set[str] = set()
        for engine in dict.fromkeys(engines):
            command = _engine_command(engine)
            if command is None:
                errors.append(
                    f"{role}: engine not registered in ghdag: {engine}; register it "
                    f"through engine_modules in .ghdag/config.yml or remove it from "
                    f"issuesmith.yaml `engines.{role}`"
                )
                continue
            if command in seen_commands:
                continue
            seen_commands.add(command)
            if shutil.which(command) is None:
                errors.append(f"{role}: command not found: {command} (engine {engine})")

    errors.extend(heavy_model_errors(state))
    errors.extend(light_model_errors(state))

    if "implementation" in _setting("ROLE_ENGINES"):
        implementation = resolve("implementation")
        cursor_command = _engine_command("cursor")
        if (
            implementation.engine == "cursor"
            and cursor_command is not None
            and shutil.which(cursor_command) is not None
        ):
            try:
                models = _cursor_models(cursor_command)
            except RuntimeError as exc:
                errors.append(f"implementation: {exc}")
            else:
                if implementation.model != "auto" and implementation.model not in models:
                    errors.append(
                        f"implementation: unavailable Cursor model: {implementation.model}"
                    )

    module_steps = _module_declared_step_ids()
    workflow = _load_workflow()
    found: set[str] = set()
    for handler_name, step in _iter_steps(workflow):
        step_id = str(step["id"])
        if step_id not in module_steps:
            continue
        found.add(step_id)
        if step.get("engine") != "shell" or step.get("model") != "bash":
            errors.append(
                f"workflow drift: {handler_name}.{step_id}="
                f"{step.get('engine')}/{step.get('model')} expected shell/bash"
            )
    missing = sorted(module_steps - {REPAIR_STEP_ID} - found)
    if missing:
        errors.append(
            f"module-declared steps missing from workflow: {', '.join(missing)}"
        )
    return errors


def _parse_variables(variables: list[str]) -> dict[str, str]:
    parsed_variables: dict[str, str] = {}
    for value in variables:
        if "=" in value:
            key, _, raw = value.partition("=")
            parsed_variables[key] = raw
    return parsed_variables


def _issue_number_from_variables(variables: list[str]) -> int | None:
    """Parse optional issue_number= from CLI variable tokens; invalid values become None."""
    raw = _parse_variables(variables).get("issue_number", "")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_template(template_path: str) -> str:
    return read_user_text(
        template_path,
        what="template",
        missing_hint=(
            "pass an existing template file; step templates live in "
            f"{get_config().paths.template_dir}"
        ),
    )


def _render_template(template_path: str, variables: list[str]) -> str:
    from ghdag.pipeline import TemplateVariableError

    template = string.Template(_read_template(template_path))
    parsed_variables = _parse_variables(variables)
    missing = sorted(set(template.get_identifiers()) - set(parsed_variables))
    if missing:
        raise TemplateVariableError(
            f"template expansion error ({template_path}): undefined variables: {missing}"
        )
    return template.substitute(parsed_variables)


def _working_directory(cwd: str | None) -> Path | None:
    if cwd is None:
        return None
    path = Path(cwd)
    if not path.is_absolute():
        path = _setting("REPO_ROOT") / path
    path = path.resolve()
    if not path.is_dir():
        raise InvalidValueError(
            f"working directory does not exist: {path}",
            hint="pass an existing directory to --cwd",
        )
    return path


def _metrics_recorder() -> MetricsRecorder:
    from issuesmith.metrics_events import metrics_sink

    return MetricsRecorder(metrics_sink(get_config().paths.metrics))


def _resolve_timeout_sec(role: str) -> float:
    state = load_state()
    timeout = state[role].get("timeout_sec")
    if timeout:
        return float(timeout)
    return _setting("DEFAULT_TIMEOUTS")[role]


def _failure_class_from_value(value: str) -> FailureClass | None:
    """Return the FailureClass member whose value is ``value``, or None if unknown."""
    return next((m for m in FailureClass if m.value == value), None)


def _record_task_metrics(
    *,
    role: str,
    engine: str,
    model: str,
    template: str | None,
    status: str,
    started_at: float,
    finished_at: float,
    usage,
    failure_class: str | None = None,
    failure_detail: str | None = None,
) -> None:
    tags: dict[str, str] = {
        "role": role,
        "template": template or "",
    }
    parent_uuid = env_vars.task_uuid()
    if parent_uuid:
        tags["parent_uuid"] = parent_uuid
    if failure_class is not None:
        tags["failure_class"] = failure_class
    if failure_detail:
        tags["failure_detail"] = failure_detail
    failure_enum: FailureClass | None = None
    if failure_class is not None:
        failure_enum = _failure_class_from_value(failure_class)
    _metrics_recorder().record(
        TaskMetrics(
            uuid=str(uuid.uuid4()),
            engine=engine,
            model=model,
            wall_time_sec=round(finished_at - started_at, 3),
            token_count=usage.token_count if usage else None,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            failure_class=failure_enum,
            cost_usd=usage.cost_usd if usage else None,
            cache_read_tokens=usage.cache_read_tokens if usage else None,
            cache_creation_tokens=usage.cache_creation_tokens if usage else None,
            additional_tags=tags,
        )
    )


def _engine_paused(engine_name: str, *snapshots: Any) -> bool:
    """True if any snapshot marks the engine as paused."""
    for snap in snapshots:
        state = snap.engines.get(engine_name)
        if state is not None and state.status == "paused":
            return True
    return False


def _earliest_paused_resume_at(
    all_engines: list[str], *snapshots: Any
) -> datetime | None:
    """Return the earliest resume_at among all paused engines across snapshots."""
    resume_ats: list[datetime] = []
    for eng in all_engines:
        for snap in snapshots:
            state = snap.engines.get(eng)
            if state is not None and state.status == "paused" and state.resume_at is not None:
                resume_ats.append(state.resume_at)
    return min(resume_ats) if resume_ats else None


def _declare_begin(
    quota_gate: QuotaGate,
    task_uuid: str,
    engine: str,
    role: str,
    route_engines: tuple[str, ...] = (),
) -> None:
    """Declare the LLM run on the ghdag task's running row; deny -> RetrySignal."""
    if not task_uuid:
        return
    try:
        decision = quota_gate.begin_run(task_uuid=task_uuid, engine=engine)
    except (OSError, ValueError) as exc:
        print(
            f"[issuesmith-engine] WARNING: quota declare failed: {exc}",
            file=sys.stderr,
        )
        return
    if not decision.allowed:
        raise RetrySignal(
            reason=RetryReason.QUOTA_PAUSED,
            after=decision.resume_at,
            role=role,
            engines=route_engines,
            cause=decision.cause or "",
        )


def _raise_engine_transient(
    *,
    engine: str,
    role: str,
    reason: str,
    quota_gate: QuotaGate | None = None,
) -> None:
    """Pause the engine briefly and schedule a quota-gated retry (#6604, #7397)."""
    gate = quota_gate if quota_gate is not None else task_quota(_setting("QUOTA_STATE_PATH"))
    now = datetime.now(timezone.utc)
    resume_at = now + timedelta(seconds=_ENGINE_TRANSIENT_PAUSE_SEC)
    gate.report(
        engine=engine,
        status="paused",
        observed_at=now,
        resume_at=resume_at,
        reason=reason,
    )
    raise RetrySignal(
        reason=RetryReason.ENGINE_TRANSIENT, after=resume_at, role=role
    )


def _guarded_transient_key(task_uuid: str, template: str) -> str:
    return f"{task_uuid}:{template}"


def _parse_guarded_transient_file(raw: str) -> dict[str, int]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    counts: dict[str, int] = {}
    for key, value in data.items():
        if isinstance(value, int):
            counts[str(key)] = value
    return counts


def _write_guarded_transient_state_unlocked(
    path: Path, data: dict[str, int]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _guarded_transient_lock_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.lock")


def _read_guarded_transient_unlocked(path: Path) -> dict[str, int]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return _parse_guarded_transient_file(raw)


def _increment_guarded_transient_count(task_uuid: str, template: str) -> int:
    path = _setting("_GUARDED_TRANSIENT_STATE_FILE")
    path.parent.mkdir(parents=True, exist_ok=True)
    key = _guarded_transient_key(task_uuid, template)
    with file_lock(_guarded_transient_lock_path(path)):
        data = _read_guarded_transient_unlocked(path)
        data[key] = int(data.get(key, 0)) + 1
        updated = int(data[key])
        _write_guarded_transient_state_unlocked(path, data)
        return updated


def _clear_transient_count(key: str) -> None:
    path = _setting("_GUARDED_TRANSIENT_STATE_FILE")
    if not path.is_file():
        return
    with file_lock(_guarded_transient_lock_path(path)):
        data = _read_guarded_transient_unlocked(path)
        data.pop(key, None)
        _write_guarded_transient_state_unlocked(path, data)


def _transient_kind(proc: _EngineProcess) -> str | None:
    if (proc.stdout or "").strip():
        return None
    if proc.returncode == 0:
        return "empty_output"
    stderr = (proc.stderr or "").strip()
    if not stderr and not proc.failure_class:
        return "unclassified_failure"
    return None


def _maybe_raise_guarded_transient(
    proc: _EngineProcess,
    *,
    role: str,
    tier: str | None,
    template_path: str,
) -> None:
    kind = _transient_kind(proc)
    if kind is None:
        return
    task_uuid = env_vars.task_uuid()
    if not task_uuid:
        return
    template_name = Path(template_path).name
    key = _guarded_transient_key(task_uuid, template_name)
    count = _increment_guarded_transient_count(task_uuid, template_name)
    if count > _GUARDED_TRANSIENT_MAX:
        _clear_transient_count(key)
        return
    engine = proc.engine_used or resolve(role, tier).engine
    print(
        f"[issuesmith-engine] transient {kind} role={role} engine={engine} "
        f"count={count}/{_GUARDED_TRANSIENT_MAX}",
        file=sys.stderr,
    )
    _raise_engine_transient(
        engine=engine,
        role=role,
        reason=f"engine_transient: {kind}",
    )


def _declare_finish(quota_gate: QuotaGate, task_uuid: str) -> None:
    """Remove the task's running row declared by _declare_begin."""
    if not task_uuid:
        return
    try:
        quota_gate.finish_run(task_uuid=task_uuid)
    except (OSError, ValueError) as exc:
        print(
            f"[issuesmith-engine] WARNING: quota declare failed: {exc}",
            file=sys.stderr,
        )


def _execute(
    role: str,
    content: str,
    *,
    cwd: str | None = None,
    template: str | None = None,
    tier: str | None = None,
    engine: str | None = None,
    isolation: bool | None = None,
    require_setup: bool = True,
) -> _EngineProcess:
    selection = resolve(role, tier)
    scripted_stdout = _scripted_reply_for(role, template)
    if scripted_stdout is not None:
        return _EngineProcess(
            args=[],
            returncode=0,
            stdout=scripted_stdout,
            stderr="",
            failure_class=None,
            engine_used=None,
            model_used=None,
        )
    if engine is not None:
        if engine not in _setting("ROLE_ENGINES")[role]:
            allowed = ", ".join(sorted(_setting("ROLE_ENGINES")[role]))
            raise InvalidValueError(
                f"{role} engine must be one of: {allowed}",
                hint=f"choose one of: {allowed}",
            )
        if engine != selection.engine:
            heavy = _heavy_model_for(role, engine)
            selection = RoleSelection(engine=engine, model=heavy)

    working_directory = _working_directory(cwd)
    engine_bin_dirs: tuple[Path, ...] = ()
    if working_directory is not None:
        try:
            setup_dirs = ensure_setup(working_directory)
            engine_bin_dirs = tuple(setup_dirs)
        except (TargetSetupError, TargetChecksError) as exc:
            if require_setup:
                return _EngineProcess(
                    args=[],
                    returncode=1,
                    stdout="",
                    stderr=str(exc),
                    failure_class=FailureClass.ENGINE_ENVIRONMENT_ERROR.value,
                    engine_used=selection.engine,
                    model_used=selection.model,
                )
            print(
                "[issuesmith-engine] setup failed; continuing without setup "
                f"(require_setup=False): {exc}",
                file=sys.stderr,
            )
            engine_bin_dirs = ()
    timeout_sec = _resolve_timeout_sec(role)
    started_mono = time.monotonic()
    total_deadline = started_mono + float(timeout_sec)

    # global quota: read + write (call / rate_limit_detected) and pause checks
    quota_gate = task_quota(_setting("QUOTA_STATE_PATH"))
    quota_snap = quota_gate.snapshot()
    paused = _paused_engines(role, quota_snap)
    llm_route = _build_role_route(role, selection, tier, paused)
    if not llm_route:
        candidates = tuple(
            engine for engine, _ in _build_role_route(role, selection, tier, ())
        )
        after = _earliest_paused_resume_at(list(candidates), quota_snap)
        raise RetrySignal(
            reason=RetryReason.QUOTA_PAUSED,
            after=after,
            role=role,
            engines=candidates,
            cause="route_empty",
        )

    remaining_timeout = total_deadline - time.monotonic()
    if remaining_timeout < 1.0:
        raise RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None, role=role)
    timeout_sec = remaining_timeout

    task_uuid = env_vars.task_uuid()
    route_engines = tuple(dict.fromkeys(eng for eng, _ in llm_route))
    _declare_begin(quota_gate, task_uuid, llm_route[0][0], role, route_engines)

    route_engine, route_model = llm_route[0]
    print(
        f"[issuesmith-engine] start role={role} engine={route_engine} "
        f"model={route_model} tier={tier or 'heavy'} "
        f"cwd={working_directory or Path.cwd()}",
        file=sys.stderr,
    )


    additional_tags = {
        "role": role,
        "template": template or "",
        "tier": tier or "heavy",
    }

    started_at = time.time()

    engine_invoked = False
    wip_worktree = (
        working_directory if role == "implementation" and working_directory else None
    )
    call_guard = _engine_signal_guard if wip_worktree is not None else nullcontext

    def _maybe_wip(reason: str) -> None:
        if engine_invoked and wip_worktree is not None:
            _try_wip_commit(wip_worktree, reason)

    try:
        try:
            with call_guard():
                with _engine_child_env(role, engine_bin_dirs):
                    engine_invoked = True
                    result = call(
                        content,
                        route=llm_route,
                        timeout=int(timeout_sec),
                        cwd=working_directory,
                        permission=_ISSUESMITH_PERMISSION,
                        permission_overrides=_PERMISSION_OVERRIDES,
                        additional_tags=additional_tags,
                        quota_gate=quota_gate,
                        isolation=isolation,
                    )
        except subprocess.TimeoutExpired as exc:
            _maybe_wip("timeout")
            finished_at = time.time()
            timeout_detail = f"TimeoutExpired after {int(exc.timeout)}s"
            _record_task_metrics(
                role=role,
                engine=selection.engine,
                model=selection.model,
                template=template,
                status="timeout",
                started_at=started_at,
                finished_at=finished_at,
                usage=None,
                failure_class=FailureClass.TIMEOUT.value,
                failure_detail=timeout_detail,
            )
            return _EngineProcess(
                args=[],
                returncode=124,
                stdout="",
                stderr=f"[issuesmith-engine] {timeout_detail}",
                failure_class=FailureClass.TIMEOUT.value,
                engine_used=selection.engine,
                model_used=selection.model,
            )

        # F2: host-side workaround until ghdag classifies RATE_LIMIT.
        rate_evidence = None
        stderr_text = ""
        if result.returncode != 0 and result.failure_class is None:
            stderr_text = result.stderr or ""
            rate_evidence = _rate_limit_evidence(stderr_text)
            if rate_evidence is None and any(
                _rate_limit_line_matches(line) for line in stderr_text.splitlines()
            ):
                normalized = _normalize_rate_limit_evidence(stderr_text)
                rate_evidence = normalized or "rate limit detected"
        if rate_evidence is not None:
            observed_at = datetime.now(timezone.utc)
            resume_at = observed_at + timedelta(
                seconds=_DEFAULT_PAUSE_TTL_SEC
            )
            report_reason = (
                "rate_limit_detected"
                if rate_evidence == "rate limit detected" and not stderr_text.strip()
                else f"rate_limit_detected: {rate_evidence}"
            )
            quota_gate.report(
                engine=result.engine_used,
                status="paused",
                observed_at=observed_at,
                resume_at=resume_at,
                reason=report_reason,
            )
            rate_quota_snap = quota_gate.snapshot()
            paused_after = set(paused)
            paused_after.add(result.engine_used)
            paused_after.update(_paused_engines(role, rate_quota_snap))
            retry_route = _build_role_route(
                role, selection, tier, frozenset(paused_after)
            )
            if retry_route:
                with call_guard():
                    with _engine_child_env(role, engine_bin_dirs):
                        engine_invoked = True
                        result = call(
                            content,
                            route=retry_route,
                            timeout=int(timeout_sec),
                            cwd=working_directory,
                            permission=_ISSUESMITH_PERMISSION,
                            permission_overrides=_PERMISSION_OVERRIDES,
                            additional_tags=additional_tags,
                            quota_gate=quota_gate,
                            isolation=isolation,
                        )
            else:
                _maybe_wip(_wip_reason_retry(RetryReason.RATE_LIMITED))
                raise RetrySignal(reason=RetryReason.RATE_LIMITED, after=resume_at)

        if result.failure_class is FailureClass.ENGINE_ENVIRONMENT_ERROR:
            _maybe_wip(_wip_reason_retry(RetryReason.ENGINE_ENVIRONMENT_ERROR))
            raise RetrySignal(
                reason=RetryReason.ENGINE_ENVIRONMENT_ERROR, after=None
            )
    except _EngineSignaled as sig:
        # Covers both the first call and the rate-limit retry call.
        _maybe_wip(f"signal {sig.signame}")
        raise SystemExit(128 + sig.signum) from None
    finally:
        _declare_finish(quota_gate, task_uuid)

    finished_at = time.time()
    if result.failure_class is FailureClass.TIMEOUT:
        status = "timeout"
    elif result.returncode == 0:
        status = "success"
    else:
        status = "failed"

    diagnostic_stderr = ""
    if result.returncode != 0:
        diagnostic_stderr = _truncate_failure_stderr(result.stderr or "")

    failure_class_value = (
        result.failure_class.value if result.failure_class else None
    )
    _record_task_metrics(
        role=role,
        engine=result.engine_used,
        model=result.model_used,
        template=template,
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        usage=result.usage,
        failure_class=failure_class_value,
        failure_detail=diagnostic_stderr or failure_class_value or None,
    )
    if (
        result.returncode != 0
        and result.failure_class is FailureClass.QUOTA_EXHAUSTED
    ):
        _maybe_wip(_wip_reason_retry(RetryReason.QUOTA_PAUSED))
        post_quota_snap = quota_gate.snapshot()
        engine_used = result.engine_used
        after = _earliest_paused_resume_at([engine_used], post_quota_snap)
        raise RetrySignal(
            reason=RetryReason.QUOTA_PAUSED,
            after=after,
            role=role,
            engines=(engine_used,),
            cause="quota_exhausted",
        )
    if (
        result.returncode != 0
        and result.failure_class is FailureClass.ENGINE_ERROR
    ):
        _maybe_wip(_wip_reason_retry(RetryReason.ENGINE_TRANSIENT))
        _raise_engine_transient(
            engine=result.engine_used,
            role=role,
            quota_gate=quota_gate,
            reason="engine_transient: ENGINE_ERROR",
        )
    if result.returncode != 0:
        if (
            result.failure_class is FailureClass.TIMEOUT
            or result.returncode == 124
        ):
            _maybe_wip("timeout")
        else:
            _maybe_wip(f"exit {result.returncode}")
    return _EngineProcess(
        args=[],
        returncode=result.returncode,
        stdout=result.body,
        stderr=diagnostic_stderr,
        failure_class=failure_class_value,
        engine_used=result.engine_used,
        model_used=getattr(result, "model_used", None) or selection.model,
    )


def _emit(proc: subprocess.CompletedProcess[str]) -> int:
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode


def run_role(
    role: str,
    template_path: str,
    variables: list[str],
    cwd: str | None = None,
    tier: str | None = None,
) -> int:
    return _emit(
        _execute(
            role,
            _render_template(template_path, variables),
            cwd=cwd,
            template=Path(template_path).name,
            tier=tier,
        )
    )


def exec_file(
    role: str,
    input_path: str,
    cwd: str | None = None,
    tier: str | None = None,
    engine: str | None = None,
    *,
    isolation: bool | None = None,
) -> int:
    return _emit(
        _execute(
            role,
            Path(input_path).read_text(encoding="utf-8"),
            cwd=cwd,
            template=Path(input_path).name,
            tier=tier,
            engine=engine,
            isolation=isolation,
        )
    )


def _failure_code_for_reply_block(failure_status: str) -> str:
    suffix = "_FAILED"
    if failure_status.endswith(suffix):
        return failure_status[: -len(suffix)]
    return failure_status


def write_reply_block(
    sink: TextIO | None = None,
    *,
    outcome: str,
    code: str | None = None,
    engines: Iterable[str] | None = None,
    after: str | None = None,
    reason: str | None = None,
) -> None:
    """Write one top-level ghdag reply block to *sink* (stdout by default)."""
    out = sink if sink is not None else sys.stdout
    lines: list[str] = [f"```{REPLY_BLOCK_INFO}"]
    if outcome == "ok":
        if not code:
            raise ValueError("write_reply_block outcome ok requires code")
        lines.extend(("status: ok", f"code: {code}"))
    elif outcome == "failed":
        if not code:
            raise ValueError("write_reply_block outcome failed requires code")
        lines.extend(("status: failed", f"code: {code}"))
    elif outcome == "wait_quota":
        engine_list = list(engines or ())
        if not engine_list:
            raise ValueError("write_reply_block outcome wait_quota requires engines")
        lines.append("status: wait_quota")
        if len(engine_list) == 1:
            lines.append(f"engines: [{engine_list[0]}]")
        else:
            lines.append("engines: [" + ", ".join(engine_list) + "]")
        if after:
            lines.append(f"after: {after}")
        if reason:
            lines.append(f"reason: {reason}")
    elif outcome == "wait_slot":
        engine_list = list(engines or ())
        if not engine_list:
            raise ValueError("write_reply_block outcome wait_slot requires engines")
        if after is not None:
            raise ValueError("write_reply_block outcome wait_slot must not include after")
        lines.append("status: wait_slot")
        if len(engine_list) == 1:
            lines.append(f"engines: [{engine_list[0]}]")
        else:
            lines.append("engines: [" + ", ".join(engine_list) + "]")
        if reason:
            lines.append(f"reason: {reason}")
    elif outcome == "rejected":
        if code is not None:
            raise ValueError("write_reply_block outcome rejected must not include code")
        if engines is not None:
            raise ValueError("write_reply_block outcome rejected must not include engines")
        if after is not None:
            raise ValueError("write_reply_block outcome rejected must not include after")
        if not reason:
            raise ValueError("write_reply_block outcome rejected requires reason")
        lines.extend(("status: rejected", f"reason: {reason}"))
    else:
        raise ValueError(f"unknown reply block outcome: {outcome!r}")
    lines.append("```")
    # Always start on a fresh line: the sink is usually stdout and cannot be read
    # back, so prior output may end without a newline (#7728). A blank line is
    # harmless because reply-block parsers skip lines outside the fence.
    out.write("\n" + "\n".join(lines) + "\n")
    out.flush()


def read_redo_env(environ: Mapping[str, str] | None = None):
    """Read ghdag redo launch env (delegates to ops.redo_check)."""
    from issuesmith.ops.redo_check import read_redo_env as _read_redo_env

    if environ is None:
        return _read_redo_env()
    return _read_redo_env(environ)


def read_redo_section(path: Path) -> dict | None:
    """Parse an ``issuesmith-redo`` section from a task result file."""
    from issuesmith.ops.redo_check import read_redo_section as _read_redo_section

    return _read_redo_section(path)


def write_redo_section(sink: object, payload: dict) -> None:
    """Write an ``issuesmith-redo`` JSON fence before the reply block."""
    from issuesmith.ops.redo_check import write_redo_section as _write_redo_section

    _write_redo_section(sink, payload)


def emit_pipeline_reply(
    status: str,
    *,
    sink: TextIO | None = None,
    outcome: str | None = None,
) -> None:
    """Emit a reply block whose pipeline status value matches *status* when read back."""
    out = sink if sink is not None else sys.stdout
    resolved = outcome or ("failed" if status.endswith("_FAILED") else "ok")
    if resolved == "ok":
        write_reply_block(out, outcome="ok", code=status)
    else:
        write_reply_block(
            out, outcome="failed", code=_failure_code_for_reply_block(status)
        )


@dataclass(frozen=True)
class _LiteralReply:
    """Reply text with plain one-line ``problems`` items quoted, plus a reason when unreadable."""

    text: str
    unreadable: str | None


_PROBLEMS_ITEM_RE = re.compile(r"^(\s*)-(?: (.*))?$")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_skippable(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _quote_problems_in_fence(
    lines: list[str], report_unreadable: bool
) -> tuple[list[str], str | None]:
    """Quote plain one-line problems items in one fence body (no fence lines)."""
    out = list(lines)
    unreadable: str | None = None
    start = None
    for idx, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if body.startswith("problems:") and not body[len("problems:"):].strip(" "):
            start = idx + 1
            break
    if start is None:
        return out, None
    i = start
    while i < len(lines):
        body = lines[i].rstrip("\r\n")
        if not body.strip() or body.lstrip().startswith("#") and _indent_of(body) > 0:
            i += 1
            continue
        if body.strip() and _indent_of(body) == 0 and not body.startswith("-"):
            break
        m = _PROBLEMS_ITEM_RE.match(body)
        if m is None:
            i += 1
            continue
        dash = len(m.group(1))
        value = (m.group(2) or "").strip()
        j = i + 1
        # Look ahead for the next content line (ignoring blanks and comments).
        k = j
        while k < len(lines) and _is_skippable(lines[k]):
            k += 1
        continued = k < len(lines) and _indent_of(lines[k]) > dash
        if not value or value[0] in "'\"|>":
            while j < len(lines) and (
                not lines[j].strip() or _indent_of(lines[j]) > dash
            ):
                j += 1
            i = j
            continue
        if continued:
            if report_unreadable and unreadable is None:
                unreadable = (
                    f"problems item on line {i + 1} of the reply block continues "
                    "on the next line; write it in single quotes or as a - | block"
                )
            while j < len(lines) and (
                not lines[j].strip() or _indent_of(lines[j]) > dash
            ):
                j += 1
            i = j
            continue
        raw = m.group(2) or ""
        quoted = raw.rstrip().replace("'", "''")
        eol = lines[i][len(body):]
        out[i] = f"{m.group(1)}- '{quoted}'{eol}"
        i += 1
    return out, unreadable


def _literal_reply_problems(stdout: str) -> _LiteralReply:
    """Quote plain one-line ``problems`` items so ` #` and ``: `` are kept literally.

    Text outside ghdag reply fences is never changed. A plain item continued on
    the next line cannot be read without guessing and is reported as unreadable
    when it sits in the last closed fence.
    """
    lines = stdout.splitlines(keepends=True)
    fence_re = re.compile(rf"^```{re.escape(REPLY_BLOCK_INFO)}\s*$")
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if fence_re.match(lines[i].rstrip("\r\n")):
            j = i + 1
            while j < len(lines) and not lines[j].startswith("```"):
                j += 1
            if j < len(lines):
                spans.append((i + 1, j))
                i = j + 1
                continue
            break
        i += 1
    out = list(lines)
    unreadable: str | None = None
    for n, (a, b) in enumerate(spans):
        new_body, why = _quote_problems_in_fence(
            lines[a:b], report_unreadable=(n == len(spans) - 1)
        )
        out[a:b] = new_body
        if why is not None:
            unreadable = why
    text = "".join(out)
    return _LiteralReply(text if text != stdout else stdout, unreadable)


def extract_status_values(stdout: str) -> list[str]:
    """Return pipeline status values from the top-level ghdag reply block, if any."""
    try:
        _, block = split_reply_block(stdout)
    except ReplyBlockError:
        return [PIPELINE_REPLY_BLOCK_FAILED]
    if block is None:
        return []
    value = pipeline_status_from_reply_block(block)
    return [value] if value is not None else []


def text_without_reply_block(text: str) -> str:
    """Return *text* with the top-level reply block removed."""
    try:
        body, _ = split_reply_block(text)
    except ReplyBlockError as exc:
        remainder = getattr(exc, "remainder", None)
        body = remainder if remainder is not None else text
    return body


@dataclass(frozen=True)
class VerifiedFailure:
    kind: Literal["declined", "process_failed", "verify_failed", "reply_invalid"]
    detail: str
    code: str = ""


def _last_reason_colon_line(text: str) -> str:
    last = ""
    for line in text.splitlines():
        if line.lstrip().startswith("REASON:"):
            last = line
    return last


def _is_excluded_failure_reason_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("```"):
        return True
    return False


def _last_nonempty_failure_reason_line(text: str) -> str:
    for line in reversed(text_without_reply_block(text).splitlines()):
        if not _is_excluded_failure_reason_line(line):
            return line
    return ""


def failure_reason(text: str) -> str:
    """Extract human-readable failure text from order output (refs #9643)."""
    try:
        _, block = split_reply_block(text)
    except ReplyBlockError:
        block = None
    if block is not None and block.status == "failed" and block.reason:
        return str(block.reason).strip()

    reason_line = _last_reason_colon_line(text)
    if reason_line:
        return reason_line.strip()

    fallback = _last_nonempty_failure_reason_line(text)
    if fallback:
        return fallback.strip()
    return ""


def _verified_main_order_failure(stdout: str) -> VerifiedFailure:
    invalid = _reply_block_error_detail(stdout)
    if invalid:
        return VerifiedFailure("reply_invalid", invalid)
    if extract_status_values(stdout):
        code = ""
        try:
            _, block = split_reply_block(stdout)
        except ReplyBlockError:
            block = None
        if block is not None and block.status == "failed":
            code = str(block.code or "")
        return VerifiedFailure("declined", failure_reason(stdout), code)
    return VerifiedFailure("process_failed", failure_reason(stdout))


def _notify_verified_failure(
    on_failure: Callable[[VerifiedFailure], None] | None,
    failure: VerifiedFailure,
) -> None:
    if on_failure is not None:
        on_failure(failure)


def _write_llm_output(text: str) -> None:
    """Write LLM order output to stderr (not mixed with engine reply blocks on stdout)."""
    if not text:
        return
    sys.stderr.write(text)
    if not text.endswith("\n"):
        sys.stderr.write("\n")


_REPLY_RETRY_TAIL_CHARS = 4000

_REPLY_PROBLEMS_EXAMPLE = (
    "problems:\n"
    "  - 'src/a.py: the check is missing: add it'\n"
    "  - |\n"
    "    - multi-line finding: kept as one string\n"
)


def _reply_block_error_detail(stdout: str) -> str | None:
    """Return ghdag reply-block parse error as code and message when parsing fails."""
    try:
        split_reply_block(stdout)
    except ReplyBlockError as exc:
        detail = f"{exc.code}: {exc.message}"
        if exc.hint:
            detail += f" (hint: {exc.hint})"
        return detail
    return None


def _reply_statuses(reply: _LiteralReply) -> list[str]:
    if reply.unreadable:
        return [PIPELINE_REPLY_BLOCK_FAILED]
    return extract_status_values(reply.text)


def _reply_contract_violation(statuses: list[str]) -> str | None:
    """Return a one-line violation summary when reply shape is malformed, else None."""
    if len(statuses) == 1 and statuses[0] != PIPELINE_REPLY_BLOCK_FAILED:
        return None
    if len(statuses) == 1:
        return "reply block could not be parsed"
    return "no reply block with a status code was found"


def _render_reply_retry_order(
    previous_stdout: str,
    violation: str,
    success_statuses: list[str],
    failure_status: str,
) -> str:
    """Build the one-shot reorder prompt for a malformed reply block (#8302)."""
    tail = previous_stdout[-_REPLY_RETRY_TAIL_CHARS:]
    fence = REPLY_BLOCK_INFO
    failure_code = _failure_code_for_reply_block(failure_status)
    success_list = ", ".join(success_statuses)
    return (
        "Your previous reply violated the output contract. "
        "Do not redo the work or change files. "
        "Re-emit the same result as exactly one reply block.\n\n"
        f"Contract violation: {violation}\n\n"
        "Previous reply (tail):\n"
        f"{tail}\n\n"
        "Reply block rules:\n"
        f"- One fenced block starting with ```{fence} on its own line\n"
        "- Close the fence with ``` on its own line; put no text on the same line "
        "after ```\n"
        "- Exactly one status line inside the block\n"
        f"- Allowed success codes: {success_list}\n"
        f"- On failure use status: failed with code: {failure_code} "
        f"(from {failure_status})\n"
        "- Keep the same status, code and every problems item; "
        "change only the YAML formatting\n"
        '- Quote any value that contains ": " or " #" with double quotes, '
        "or write it as a block scalar (|)\n"
        "- Each problems entry must be one string: wrap it in single quotes "
        "(double any single quotes inside) or use a block scalar with - |\n"
        "- Quoted or block form lets colons, \" #\", leading - or *, etc. appear "
        "literally inside an entry\n"
        "Example problems list:\n"
        f"{_REPLY_PROBLEMS_EXAMPLE}"
    )


@dataclass(frozen=True)
class GuardedRun:
    """Result of a guarded order: output plus failure class, engine and model.

    ghdag produces ``FailureClass.REJECTED`` on an engine run only when the
    configured model is not available (claude, codex and cursor adapters), and
    the review path does not retry it, so ``REJECTED`` means exactly that here.
    ``model_unavailable`` is the single place that decision is made.
    """

    returncode: int
    stdout: str
    failure_class: FailureClass | None
    engine: str | None
    model: str | None

    @property
    def model_unavailable(self) -> bool:
        return (
            self.returncode != 0 and self.failure_class is FailureClass.REJECTED
        )


def _guarded_failure_class(proc: object) -> FailureClass | None:
    value = getattr(proc, "failure_class", None)
    if isinstance(value, FailureClass):
        return value
    if not value:
        return None
    return _failure_class_from_value(value)


def _run_guarded_order_run(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
    out: TextIO | None = None,
    extra_env: Mapping[str, str] | None = None,
    require_setup: bool = True,
) -> GuardedRun:
    """Run an order and verify its marker. Returns a GuardedRun.

    Success: exit 0 and exactly one reply block with an allowed status code.
    """
    sink = out if out is not None else sys.stdout
    variables_for_render = list(variables)
    issue_body_path: str | None = None
    template_file = Path(template_path)
    try:
        if template_file.is_file():
            template = string.Template(
                template_file.read_text(encoding="utf-8")
            )
            parsed = _parse_variables(variables)
            needed = set(template.get_identifiers())
        else:
            parsed = _parse_variables(variables)
            needed = set()
        if (
            "issue_body_file" in needed
            and "issue_body_file" not in parsed
            and parsed.get("issue_number")
        ):
            from issuesmith.ops.dispatch import fetch_issue_inputs

            body, _labels = fetch_issue_inputs(parsed)
            if not body.strip():
                emit_pipeline_reply(failure_status, sink=sink)
                issue_num = parsed["issue_number"]
                print(
                    f"REASON: issue body fetch failed for #{issue_num}",
                    file=sink,
                )
                return GuardedRun(1, "", None, None, None)
            fd, issue_body_path = tempfile.mkstemp(
                prefix="issuesmith-issue-", suffix=".md"
            )
            os.close(fd)
            Path(issue_body_path).write_text(body, encoding="utf-8")
            variables_for_render = [
                *variables,
                f"issue_body_file={issue_body_path}",
            ]
        with _with_env(extra_env):
            proc = _execute(
                role,
                _render_template(template_path, variables_for_render),
                cwd=cwd,
                template=Path(template_path).name,
                tier=tier,
                require_setup=require_setup,
            )
        _maybe_raise_guarded_transient(
            proc, role=role, tier=tier, template_path=template_path
        )
    finally:
        if issue_body_path is not None:
            path = Path(issue_body_path)
            if path.is_file():
                path.unlink()
    reply = _literal_reply_problems(proc.stdout)
    statuses = _reply_statuses(reply)
    violation: str | None = None
    if proc.returncode == 0 and (proc.stdout or "").strip():
        violation = _reply_contract_violation(statuses)
        if (
            violation == "reply block could not be parsed"
            and statuses == [PIPELINE_REPLY_BLOCK_FAILED]
        ):
            if reply.unreadable:
                violation = f"{violation}: {reply.unreadable}"
            elif detail := _reply_block_error_detail(reply.text):
                violation = f"{violation}: {detail}"
    if violation is not None and _scripted_reply_for(role, template_path) is None:
        print(
            f"[issuesmith-engine] reply contract retry: {violation}",
            file=sys.stderr,
        )
        _write_llm_output(proc.stdout)
        sys.stderr.write(proc.stderr or "")
        with _with_env(extra_env):
            proc = _execute(
                role,
                _render_reply_retry_order(
                    proc.stdout, violation, success_statuses, failure_status
                ),
                cwd=cwd,
                template=Path(template_path).name,
                tier=tier,
                engine=getattr(proc, "engine_used", None),
                require_setup=require_setup,
            )
        _maybe_raise_guarded_transient(
            proc, role=role, tier=tier, template_path=template_path
        )
        reply = _literal_reply_problems(proc.stdout)
        retry_violation = _reply_contract_violation(_reply_statuses(reply))
        if retry_violation is None:
            print(
                "[issuesmith-engine] reply contract retry result: parsed",
                file=sys.stderr,
            )
        else:
            print(
                "[issuesmith-engine] reply contract retry result: still invalid: "
                f"{retry_violation}",
                file=sys.stderr,
            )
    _write_llm_output(proc.stdout)
    sys.stderr.write(proc.stderr)
    reply = _literal_reply_problems(proc.stdout)
    statuses = _reply_statuses(reply)
    if (
        proc.returncode == 0
        and len(statuses) == 1
        and statuses[0] in success_statuses
    ):
        emit_pipeline_reply(statuses[0], sink=sink)
        return GuardedRun(
            0,
            reply.text,
            _guarded_failure_class(proc),
            getattr(proc, "engine_used", None),
            getattr(proc, "model_used", None),
        )
    emit_pipeline_reply(failure_status, sink=sink)
    if proc.returncode != 0:
        print(f"REASON: role process exited with code {proc.returncode}", file=sink)
    elif (contract_violation := _reply_contract_violation(statuses)) is not None:
        print(
            f"REASON: status contract violated: {contract_violation}",
            file=sink,
        )
    else:
        expected = ", ".join(success_statuses)
        print(
            f"REASON: status '{statuses[0]}' is not an allowed marker ({expected})",
            file=sink,
        )
    out_stdout = reply.text
    if proc.returncode != 0:
        evidence_lines: list[str] = []
        stderr_tail = _truncate_failure_stderr(proc.stderr or "")
        for line in stderr_tail.splitlines():
            evidence_lines.append(f"ENGINE_STDERR_TAIL: {line}")
        fc = getattr(proc, "failure_class", None)
        evidence_lines.append(f"ENGINE_FAILURE: {fc if fc else 'none'}")
        if evidence_lines:
            if out_stdout and not out_stdout.endswith("\n"):
                out_stdout += "\n"
            out_stdout += "\n".join(evidence_lines) + "\n"
    return GuardedRun(
        1,
        out_stdout,
        _guarded_failure_class(proc),
        getattr(proc, "engine_used", None),
        getattr(proc, "model_used", None),
    )


def _run_guarded_order(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
    out: TextIO | None = None,
    extra_env: Mapping[str, str] | None = None,
    require_setup: bool = True,
) -> tuple[int, str]:
    """Run an order and verify its marker. Returns (returncode, stdout)."""
    run = _run_guarded_order_run(
        role,
        template_path,
        variables,
        success_statuses,
        failure_status,
        cwd=cwd,
        tier=tier,
        out=out,
        extra_env=extra_env,
        require_setup=require_setup,
    )
    return run.returncode, run.stdout


def run_guarded_output(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    require_setup: bool = True,
) -> tuple[int, str]:
    """Like run_guarded but writes LLM output and failure markers only to stderr."""
    return _run_guarded_order(
        role,
        template_path,
        variables,
        success_statuses,
        failure_status,
        cwd=cwd,
        tier=tier,
        out=sys.stderr,
        extra_env=extra_env,
        require_setup=require_setup,
    )


def run_guarded_result(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    require_setup: bool = True,
) -> GuardedRun:
    """Like run_guarded_output but returns a GuardedRun with the failure class, engine and model."""
    return _run_guarded_order_run(
        role,
        template_path,
        variables,
        success_statuses,
        failure_status,
        cwd=cwd,
        tier=tier,
        out=sys.stderr,
        extra_env=extra_env,
        require_setup=require_setup,
    )


def _run_emit_order(
    role: str,
    template_path: str,
    variables: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
) -> tuple[int, str]:
    """Run an order in engine-emit mode (#2547/#2550).

    Success is exit 0 only. A reply block from the order is a failure signal (the
    caller issues the success marker).
    """
    run = run_order(
        role,
        _render_template(template_path, variables),
        cwd=cwd,
        template=Path(template_path).name,
        tier=tier,
    )
    statuses = list(run.reported)
    if run.returncode == 0 and not statuses:
        return 0, run.stdout
    emit_pipeline_reply(failure_status)
    if run.returncode != 0:
        reason = f"role process exited with code {run.returncode}"
    else:
        # In emit mode a reply block from the LLM is a failure signal (the engine
        # issues the success marker, so order status is either intentional failure
        # or a contract violation).
        reason = (
            f"order reported status values {statuses} — treated as failure "
            "(engine-emit mode issues the success marker itself)"
        )
    print(f"REASON: {reason}")
    print(f"REASON: {reason}", file=sys.stderr)
    return 1, run.stdout


@dataclass(frozen=True)
class OrderRun:
    """Result of running a rendered LLM order (engine-emit semantics)."""

    returncode: int
    stdout: str
    reported: tuple[str, ...]
    failure_class: str | None = None

    def exit_overridden(self, worktree: Path, base_branch: str) -> bool:
        """Whether a non-zero exit is overridden by commits past origin/<base_branch>."""
        if self.returncode == 0:
            return False
        if self.failure_class == FailureClass.ENGINE_ENVIRONMENT_ERROR.value:
            return False
        if self.reported:
            return False
        try:
            return (
                count_commits_excluding_wip(worktree, f"origin/{base_branch}..HEAD") > 0
            )
        except Exception:
            return False


def run_order(
    role: str,
    order: str,
    *,
    cwd: str | None,
    template: str,
    tier: str | None = None,
) -> OrderRun:
    """Run a rendered order through the engine without emitting failure markers."""
    proc = _execute(role, order, cwd=cwd, template=template, tier=tier)
    _write_llm_output(proc.stdout)
    sys.stderr.write(proc.stderr)
    return OrderRun(
        returncode=proc.returncode,
        stdout=proc.stdout,
        reported=tuple(extract_status_values(proc.stdout)),
        failure_class=getattr(proc, "failure_class", None),
    )


def pre_llm_violations(
    step_cfg: "Any",
    context: Mapping[str, str],
) -> list[Violation]:
    """Return non-repairable blocking violations from pre-LLM gates, else []."""
    from issuesmith.config import ConfigError
    from issuesmith.gates import resolve_gate
    from issuesmith.gates.base import ContractInput
    from issuesmith.repair import apply_auto_fixes, evaluate_requires

    pre_gates = _build_pre_gates(step_cfg, dict(context))
    if not pre_gates:
        return []

    from issuesmith.ops.dispatch import fetch_issue_inputs

    body, labels = fetch_issue_inputs(dict(context))
    inp = ContractInput(body=body, labels=labels)
    result = evaluate_requires(pre_gates, body, labels)

    if result.gate_error is not None:
        return []

    if not result.blocking:
        return []

    has_auto_fixable = any(v.auto_fixable for v in result.blocking)
    if has_auto_fixable:
        result, inp = apply_auto_fixes(result, pre_gates, inp)

    if not result.blocking:
        return []

    def _repairable_for_rule(rule_id: str) -> bool:
        gid = next(
            (g for g in pre_gates if rule_id == g or rule_id.startswith(g + ".")),
            "",
        )
        if not gid:
            return True
        try:
            return resolve_gate(gid).repairable
        except ConfigError:
            return True

    return [v for v in result.blocking if not _repairable_for_rule(v.rule_id)]


def _build_pre_gates(
    step_cfg: "Any",
    context: dict[str, str],
) -> dict[str, object]:
    """Build pre_llm=True gates for pre-LLM evaluation."""
    from issuesmith.config import ConfigError
    from issuesmith.gates import GateBuildContext, GateBuildError, resolve_gate

    pre_gate_ids: list[str] = []
    for gid in step_cfg.requires:
        try:
            entry = resolve_gate(gid)
        except ConfigError:
            continue
        if getattr(entry, "pre_llm", False):
            pre_gate_ids.append(gid)
    if not pre_gate_ids:
        return {}

    worktree_path_str = context.get("worktree_path") or context.get("target_worktree_path") or ""
    base_branch = context.get("base_branch", "main")
    allow_paths_raw = context.get("allow_paths", "")
    allow_paths = [
        p.lstrip("- ").strip()
        for p in allow_paths_raw.splitlines()
        if p.strip()
    ]
    worktree_path = Path(worktree_path_str) if worktree_path_str else None
    build_ctx = GateBuildContext(
        worktree_path=worktree_path,
        allow_paths=allow_paths,
        base_branch=base_branch,
    )
    gates: dict[str, object] = {}
    for gid in pre_gate_ids:
        try:
            gates[gid] = resolve_gate(gid).build(build_ctx)
        except (ConfigError, GateBuildError):
            pass
    return gates


def _run_pre_gate_phase(
    step_cfg: "Any",
    step_id: str,
    context: dict[str, str],
    failure_status: str,
) -> int | None:
    """Evaluate pre_llm gates before LLM execution.

    Returns None to proceed to LLM, or exit code to stop.
    """
    non_repairable = pre_llm_violations(step_cfg, context)
    if not non_repairable:
        return None

    issue_num = int(context.get("issue_number") or "0")
    workflow = context.get("workflow_name", "unknown")
    summary = get_config().language.message(
        "engine.pre_llm_gate_violation",
        step=step_id,
        messages="; ".join(v.message for v in non_repairable),
    )
    full_andon = AndonRecord(
        id=f"{workflow}:{issue_num}:{step_id}:0",
        kind="decision",
        issue=issue_num,
        step=step_id,
        summary=summary,
        options=[*redesign_options(step_id), "split", "reject"],
    )
    _raise_andon(get_forge(), full_andon)
    print(summary)
    emit_pipeline_reply(failure_status)
    return 1


def _declared_step_id(requires_step: str | None) -> str | None:
    """Resolve which step's requires/accepts to evaluate for this run-guarded invocation."""
    from issuesmith.config import get_config
    from issuesmith.metrics_events import running_step
    from issuesmith.ops.dispatch import step_body_active

    if step_body_active():
        return None

    steps = get_config().steps
    task_step = running_step()

    if requires_step is not None:
        if requires_step not in steps:
            raise InvalidValueError(
                f"--requires-step {requires_step!r} is not declared in issuesmith.yaml",
                hint="use a step id listed under steps:",
            )
        if task_step and task_step in steps and requires_step != task_step:
            raise InvalidValueError(
                f"--requires-step {requires_step!r} does not match "
                f"the running task step {task_step!r}",
                hint="omit --requires-step or pass the task's step id",
            )

    if task_step and task_step in steps:
        cfg = steps[task_step]
        if not cfg.requires and not cfg.accepts:
            return None
        return task_step

    if requires_step is not None:
        cfg = steps[requires_step]
        if not cfg.requires and not cfg.accepts:
            return None
        return requires_step

    return None


def run_guarded(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    cwd: str | None = None,
    tier: str | None = None,
    emit_status: str | None = None,
    requires_step: str | None = None,
) -> int:
    for status in success_statuses:
        if status.endswith("_SKIPPED"):
            raise InvalidValueError(
                f"success_statuses must not contain *_SKIPPED patterns: {status!r}; "
                "a skipped step is not a success — handle it with skip_verify_statuses "
                "in run_verified or a dedicated failure_status",
                hint=(
                    "remove *_SKIPPED from --success; handle skips with "
                    "--skip-verify-on in run-verified"
                ),
            )

    effective_step = _declared_step_id(requires_step)
    if effective_step is not None:
        return _run_guarded_with_requires(
            role, template_path, variables, success_statuses, failure_status,
            cwd=cwd, tier=tier, emit_status=emit_status, requires_step=effective_step,
        )

    if emit_status:
        rc, _stdout = _run_emit_order(
            role, template_path, variables, failure_status, cwd, tier
        )
        if rc == 0:
            emit_pipeline_reply(emit_status, outcome="ok")
        return rc
    rc, _stdout = _run_guarded_order(
        role, template_path, variables, success_statuses, failure_status, cwd, tier
    )
    return rc


def _run_guarded_with_requires(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    *,
    cwd: str | None,
    tier: str | None,
    emit_status: str | None,
    requires_step: str,
) -> int:
    """run_guarded with requires loop pre and post LLM."""
    from issuesmith.ops.dispatch import handle_retry_signal, resolve_step_config, run_requires_loop

    step_cfg = resolve_step_config(requires_step)

    # Build context from variables; override worktree_path with resolved --cwd
    context = _parse_variables(variables)
    if cwd is not None:
        try:
            cwd_path = _working_directory(cwd)
            if cwd_path is not None:
                context["worktree_path"] = str(cwd_path)
        except ValueError:
            pass

    issue_number = _issue_number_from_variables(variables)

    try:
        pre_rc = _run_pre_gate_phase(step_cfg, requires_step, context, failure_status)
        if pre_rc is not None:
            return pre_rc

        if emit_status:
            rc, _stdout = _run_emit_order(
                role, template_path, variables, failure_status, cwd, tier
            )
        else:
            rc, _stdout = _run_guarded_order(
                role, template_path, variables, success_statuses, failure_status, cwd, tier
            )
        if rc != 0:
            reported = [s for s in extract_status_values(_stdout) if s not in success_statuses]
            if reported:
                print(
                    f"[issuesmith-engine] order reported failure ({', '.join(reported)}); "
                    "not overriding with HEAD-ahead",
                    file=sys.stderr,
                )
                return rc
            worktree_path = context.get("worktree_path") or context.get(
                "target_worktree_path"
            )
            order_run = OrderRun(rc, _stdout, tuple(reported))
            if worktree_path and order_run.exit_overridden(
                Path(worktree_path), context.get("base_branch", "main")
            ):
                print(
                    "[issuesmith-engine] HEAD advanced past base; "
                    "proceeding to requires loop despite LLM exit code",
                    file=sys.stderr,
                )
            else:
                return rc

        post_rc = run_requires_loop(step_cfg, requires_step, context)
        accepts = getattr(step_cfg, "accepts", ())
        if post_rc is None and isinstance(accepts, (list, tuple)) and accepts:
            post_rc = run_requires_loop(
                step_cfg, requires_step, context, origin="accepts"
            )
    except RetrySignal as sig:
        handle_retry_signal(sig, requires_step, issue_number)
        return 0

    print()  # guarantee line boundary after LLM/repair stdout (#4159)
    if post_rc is None:
        from issuesmith.ops.dispatch import print_derived_allow_paths

        print_derived_allow_paths(context)
        if emit_status:
            emit_pipeline_reply(emit_status, outcome="ok")
        return 0
    emit_pipeline_reply(failure_status)
    return post_rc


def _run_verify_command(verify_cmd: str) -> tuple[int, str]:
    proc = subprocess.run(
        verify_cmd, shell=True, capture_output=True, text=True, check=False
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def run_verified(
    role: str,
    template_path: str,
    variables: list[str],
    success_statuses: list[str],
    failure_status: str,
    verify_cmd: str,
    recover_template: str,
    max_loops: int = 2,
    cwd: str | None = None,
    tier: str | None = None,
    recover_tier: str = "light",
    skip_verify_statuses: list[str] | None = None,
    emit_status: str | None = None,
    on_failure: Callable[[VerifiedFailure], None] | None = None,
) -> int:
    """Run an LLM step under the Verify -> Recover -> Re-verify contract (#2541).

    1. Run the main order like run-guarded (marker required)
    2. Run verify_cmd (deterministic). exit 0 = PASS
    3. Pass only the FAIL report to the recover order to fix, then verify again
    4. Stop with failure_status when max_loops recoveries do not fix it

    Recovery only fixes the artifact defects Verify reported (mechanical operations
    belong to the finalizer). Only the report is passed, so the light tier suffices.
    When the run ends with a skip_verify_statuses marker (e.g. early exit on a
    dependency BLOCK) the artifact is assumed incomplete and Verify is not run.

    With emit_status (#2547): the engine, not the LLM, issues the success marker.
    The main order succeeds on exit 0 only, and a reply block from the order is a
    contract violation (removes control breakage from natural-language formatting
    drift). After Verify PASS the engine emits one ok reply block for emit_status.
    """
    if emit_status:
        emit_rc, emit_stdout = _run_emit_order(
            role, template_path, variables, failure_status, cwd, tier
        )
        if emit_rc != 0:
            _notify_verified_failure(
                on_failure, _verified_main_order_failure(emit_stdout)
            )
            return 1
    else:
        rc, stdout = _run_guarded_order(
            role, template_path, variables, success_statuses, failure_status, cwd, tier
        )
        if rc != 0:
            _notify_verified_failure(
                on_failure, _verified_main_order_failure(stdout)
            )
            return rc
        for status in skip_verify_statuses or []:
            if status in extract_status_values(stdout):
                print(f"VERIFY: SKIPPED (status={status})")
                return 0

    attempts = 0
    while True:
        verify_rc, report = _run_verify_command(verify_cmd)
        if verify_rc == 0:
            if emit_status:
                emit_pipeline_reply(emit_status, outcome="ok")
            print(f"VERIFY: PASS (recovery_attempts={attempts})")
            selection = resolve(role, tier)
            now = time.time()
            _record_task_metrics(
                role=role,
                engine=selection.engine,
                model=selection.model,
                template=Path(template_path).name + "+verify",
                status="verify_pass",
                started_at=now,
                finished_at=now,
                usage=None,
            )
            return 0
        sys.stdout.write(report)
        if attempts >= max_loops:
            emit_pipeline_reply(failure_status)
            print(f"REASON: verify still failing after {attempts} recovery attempts")
            print("[run-verified] final verify report (persisted for diagnostics):", file=sys.stderr)
            sys.stderr.write(report)
            selection = resolve(role, tier)
            now = time.time()
            _record_task_metrics(
                role=role,
                engine=selection.engine,
                model=selection.model,
                template=Path(template_path).name + "+verify",
                status="verify_fail",
                started_at=now,
                finished_at=now,
                usage=None,
            )
            _notify_verified_failure(
                on_failure, VerifiedFailure("verify_failed", report)
            )
            return 1
        attempts += 1
        report_file = tempfile.NamedTemporaryFile(
            mode="w", prefix="issuesmith-verify-", suffix=".md", delete=False
        )
        report_file.write(report)
        report_file.close()
        print(f"VERIFY: FAIL — recovery attempt {attempts}/{max_loops}")
        recover_vars = list(variables) + [f"verify_report_filename={report_file.name}"]
        rproc = _execute(
            role,
            _render_template(recover_template, recover_vars),
            cwd=cwd,
            template=Path(recover_template).name,
            tier=recover_tier,
        )
        _write_llm_output(rproc.stdout)
        sys.stderr.write(rproc.stderr)
        if rproc.returncode != 0:
            emit_pipeline_reply(failure_status)
            print(f"REASON: recovery process exited with code {rproc.returncode}")
            _notify_verified_failure(
                on_failure,
                VerifiedFailure(
                    "process_failed",
                    f"recovery process exited with code {rproc.returncode}",
                ),
            )
            return 1


def _cmd_clear(args: argparse.Namespace) -> int:
    observed = datetime.now(timezone.utc)
    gate = QuotaGate(state_path=_setting("QUOTA_STATE_PATH"))
    kind = getattr(args, "kind", None)
    if kind:
        gate.clear(engine=args.engine, observed_at=observed, kind=kind)
        cleared = f"kind={kind}"
    else:
        gate.clear(engine=args.engine, observed_at=observed)
        cleared = "all"
    snap = gate.snapshot()
    eng = snap.engines.get(args.engine)
    status = eng.status if eng is not None else "missing"
    print(f"engine clear: engine={args.engine} cleared={cleared} status={status}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    from issuesmith.cli_errors import ContractParser

    parser = ContractParser(
        command="engine",
        description="Switch issuesmith design/implementation LLMs",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    show_parser = subparsers.add_parser("show", help="show effective role assignments")
    show_parser.add_argument("--json", action="store_true")
    check_parser = subparsers.add_parser("check", help="validate commands, models, and workflow drift")
    check_parser.add_argument("--json", action="store_true")

    clear_parser = subparsers.add_parser("clear", help="clear quota pause sources for an engine")
    clear_parser.add_argument("engine")
    clear_parser.add_argument(
        "--kind",
        choices=("budget", "failure", "manual", "drain"),
        help="clear only this pause kind (default: all sources for the engine)",
    )
    clear_parser.set_defaults(func=_cmd_clear)

    switch_parser = subparsers.add_parser("switch", help="switch one role")
    switch_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    switch_parser.add_argument("engine")
    switch_parser.add_argument("--model")
    switch_parser.add_argument("--light-model")

    resolve_parser = subparsers.add_parser("resolve", help=argparse.SUPPRESS)
    resolve_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    resolve_parser.add_argument("--field", choices=("engine", "model"))
    resolve_parser.add_argument("--tier", choices=tuple(sorted(TIERS)))

    run_parser = subparsers.add_parser("run", help=argparse.SUPPRESS)
    run_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    run_parser.add_argument("template_path")
    run_parser.add_argument("--cwd")
    run_parser.add_argument("--tier", choices=tuple(sorted(TIERS)))
    run_parser.add_argument("variables", nargs="*")

    exec_parser = subparsers.add_parser("exec", help=argparse.SUPPRESS)
    exec_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    exec_parser.add_argument("input_path")
    exec_parser.add_argument("--cwd")
    exec_parser.add_argument("--tier", choices=tuple(sorted(TIERS)))
    exec_parser.add_argument("--engine")

    guarded_parser = subparsers.add_parser("run-guarded", help=argparse.SUPPRESS)
    guarded_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    guarded_parser.add_argument("template_path")
    guarded_parser.add_argument("--cwd")
    guarded_parser.add_argument("--tier", choices=tuple(sorted(TIERS)))
    guarded_parser.add_argument("--success", action="append", default=[])
    guarded_parser.add_argument("--failure-status", required=True)
    guarded_parser.add_argument("--emit-status")
    guarded_parser.add_argument("--requires-step")
    guarded_parser.add_argument("variables", nargs="*")

    verified_parser = subparsers.add_parser("run-verified", help=argparse.SUPPRESS)
    verified_parser.add_argument("role", choices=tuple(_setting("ROLE_ENGINES")))
    verified_parser.add_argument("template_path")
    verified_parser.add_argument("--cwd")
    verified_parser.add_argument("--tier", choices=tuple(sorted(TIERS)))
    verified_parser.add_argument("--success", action="append", default=[])
    verified_parser.add_argument("--failure-status", required=True)
    verified_parser.add_argument("--verify", required=True)
    verified_parser.add_argument("--recover", required=True)
    verified_parser.add_argument("--max-loops", type=int, default=2)
    verified_parser.add_argument("--recover-tier", choices=tuple(sorted(TIERS)), default="light")
    verified_parser.add_argument("--skip-verify-on", action="append", default=[])
    verified_parser.add_argument("--emit-status")
    verified_parser.add_argument("variables", nargs="*")
    return parser


_build_parser = build_parser


def show_payload() -> dict[str, Any]:
    """Return the effective role assignments ``engine show --json`` prints."""
    return {
        "state_source": state_source_label(),
        "roles": [
            {
                "role": role,
                "engine": selection.engine,
                "model": selection.model,
            }
            for role in _setting("ROLE_ENGINES")
            for selection in [resolve(role)]
        ],
    }


def check_payload() -> dict[str, Any]:
    """Return the validation result ``engine check --json`` prints."""
    errors = check_state()
    return {"ok": not errors, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.action == "show":
            if getattr(args, "json", False):
                print(json.dumps(show_payload(), ensure_ascii=False))
                return 0
            print(f"state_source\t{state_source_label()}")
            for role in _setting("ROLE_ENGINES"):
                selection = resolve(role)
                print(f"{role}\t{selection.engine}\t{selection.model}")
            return 0
        if args.action == "switch":
            switch_role(args.role, args.engine, args.model, args.light_model)
            selection = resolve(args.role)
            print(f"{args.role}: engine={selection.engine} model={selection.model}")
            print("ACCEPTED")
            return 0
        if args.action == "resolve":
            selection = resolve(args.role, args.tier)
            if args.field:
                print(getattr(selection, args.field))
            else:
                print(f"{selection.engine}\t{selection.model}")
                if args.tier == "light":
                    valid, reason = light_allowlist_status(args.role)
                    print(f"allowlist_valid: {str(valid).lower()}")
                    if not valid and reason:
                        print(f"reason: {reason}")
            return 0
        if args.action == "check":
            result = check_payload()
            errors = result["errors"]
            if getattr(args, "json", False):
                print(json.dumps(result, ensure_ascii=False))
                return 1 if errors else 0
            if errors:
                for error in errors:
                    print(f"REJECTED:{error}")
                return 1
            print("ACCEPTED")
            return 0
        if args.action == "clear":
            return args.func(args)
        if args.action == "exec":
            return exec_file(
                args.role, args.input_path, args.cwd, args.tier, args.engine
            )
        if args.action == "run-guarded":
            from issuesmith.metrics_events import record_step_started

            _read_template(args.template_path)
            record_step_started(
                get_config().paths,
                step=getattr(args, "requires_step", None),
                issue=_issue_number_from_variables(args.variables),
            )
            return run_guarded(
                args.role,
                args.template_path,
                args.variables,
                args.success,
                args.failure_status,
                args.cwd,
                args.tier,
                emit_status=args.emit_status,
                requires_step=getattr(args, "requires_step", None),
            )
        if args.action == "run-verified":
            from issuesmith.metrics_events import record_step_started

            record_step_started(
                get_config().paths,
                step=None,
                issue=_issue_number_from_variables(args.variables),
            )
            return run_verified(
                args.role,
                args.template_path,
                args.variables,
                args.success,
                args.failure_status,
                verify_cmd=args.verify,
                recover_template=args.recover,
                max_loops=args.max_loops,
                cwd=args.cwd,
                tier=args.tier,
                recover_tier=args.recover_tier,
                skip_verify_statuses=args.skip_verify_on,
                emit_status=args.emit_status,
            )
        return run_role(
            args.role, args.template_path, args.variables, args.cwd, args.tier
        )
    except RetrySignal as sig:
        from issuesmith.ops.dispatch import handle_retry_signal

        issue_number: int | None = None
        variables = getattr(args, "variables", None)
        if variables is not None:
            issue_number = _issue_number_from_variables(variables)
        handle_retry_signal(sig, args.action, issue_number)
        return 0
    except IssuesmithError as exc:
        from issuesmith.cli_errors import fail

        return fail(
            exc.code,
            exc.message,
            exc.hint,
            output_json=bool(getattr(args, "json", False)),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"REJECTED:{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
