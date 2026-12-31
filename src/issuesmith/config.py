"""issuesmith instance configuration (issuesmith.yaml).

Resolves instance-specific values (repo name, paths, engines, timezone) from a
config file so the package can be reused outside this repository.
"""

from __future__ import annotations

import difflib
import math
import re
import shlex
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from issuesmith import env as env_vars
from issuesmith.errors import IssuesmithError, read_user_text
from issuesmith.gate_registry import (
    BUILTIN_GATE_RULE_PREFIXES,
    EXTERNAL_GATE_REF_RE,
    unknown_gate_hint,
)
from issuesmith.language import EN, LanguagePack, load_language_pack
from issuesmith.rule_ids import legacy_rule_id_replacement


class ConfigError(IssuesmithError, ValueError):
    """Raised when issuesmith configuration is invalid."""

    code = "CONFIG_ERROR"

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        code: str | None = None,
    ) -> None:
        resolved = code or type(self).code
        default_hint = (
            None
            if hint is not None or resolved != "CONFIG_ERROR"
            else f"fix the issuesmith.yaml value described by: {message}"
        )
        super().__init__(message, code=resolved, hint=hint or default_hint)


def _as_int(value: Any, key_path: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(
            f"{key_path} must be an integer",
            hint=f"expected integer, got bool: {value!r}",
        )
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped, 10)
        if stripped.startswith("-") and stripped[1:].isdigit():
            return int(stripped, 10)
    raise ConfigError(
        f"{key_path} must be an integer",
        hint=f"expected integer, got {type(value).__name__}: {value!r}",
    )


def _as_float(value: Any, key_path: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(
            f"{key_path} must be a number",
            hint=f"expected number, got bool: {value!r}",
        )
    parsed: float | None = None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            pass
    if parsed is None:
        raise ConfigError(
            f"{key_path} must be a number",
            hint=f"expected number, got {type(value).__name__}: {value!r}",
        )
    if not math.isfinite(parsed) or parsed < 0:
        raise ConfigError(
            f"{key_path} must be a finite number >= 0",
            hint=f"got {value!r}; use 0 for no timeout from config",
        )
    return parsed


def _as_bool(value: Any, key_path: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(
        f"{key_path} must be a boolean",
        hint=f"expected boolean, got {type(value).__name__}: {value!r}",
    )


def _as_str(value: Any, key_path: str, *, expected: str) -> str:
    """Return value when it is a str; otherwise raise ConfigError (CONFIG_ERROR)."""
    if isinstance(value, str):
        return value
    hint = f"expected {expected}; got {value!r}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        hint += '; quote numbers, e.g. "4.7"'
    raise ConfigError(
        f"{key_path} must be a string, got {type(value).__name__}",
        hint=hint,
    )


def _str_items(raw: Any, key_path: str, *, expected: str) -> tuple[str, ...]:
    """Strings of a list; None and "" items are dropped, other non-strings raise."""
    out: list[str] = []
    for j, x in enumerate(raw):
        if x is None or x == "":
            continue
        out.append(_as_str(x, f"{key_path}[{j}]", expected=expected))
    return tuple(out)


def _optional_mapping(data: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value
    raise ConfigError(f"{key} must be a mapping, got {type(value).__name__}")


def _reject_unknown_keys(
    raw: Mapping[str, Any],
    allowed: frozenset[str],
    path: str,
) -> None:
    unknown = sorted(str(key) for key in raw if str(key) not in allowed)
    if not unknown:
        return
    paths = ", ".join(f"{path}.{key}" for key in unknown)
    allowed_sorted = ", ".join(sorted(allowed))
    raise ConfigError(
        f"unknown key(s) in {path}: {paths}",
        code="CONFIG_UNKNOWN_KEY",
        hint=f"Allowed: {allowed_sorted}",
    )


# Single-quoted: core modules must not contain the double-quoted step name (test_no_workflow_vocabulary).
MergeMethod = Literal['merge', 'squash', 'rebase']
MERGE_METHODS: tuple[MergeMethod, ...] = get_args(MergeMethod)
DEFAULT_MERGE_METHOD: MergeMethod = MERGE_METHODS[0]


_TOP_LEVEL_CONFIG_KEYS = frozenset({
    "andon",
    "api_brake",
    "concurrency",
    "derived_allow",
    "engines",
    "forbidden_pr_paths",
    "forbidden_pr_paths_except",
    "host_is_repo_checkout",
    "label_namespace",
    "label_write_guard",
    "language_pack",
    "line_configs",
    "merge_method",
    "metrics",
    "milestone_label",
    "milestone_chain",
    "observe",
    "path_env_prefixes",
    "paths",
    "phases",
    "pin_packages",
    "repo",
    "scope_gate",
    "scope_size",
    "steps",
    "supported_repos",
    "target_remotes",
    "terminal_labels",
    "terminal_without_merge",
    "timezone",
})

_ENGINE_ROLE_KEYS = frozenset({"heavy", "light", "timeout_sec"})
_PHASE_KEYS = frozenset({
    "advance_when",
    "entry_step",
    "excludes",
    "handler",
    "name",
    "preconditions",
    "repos",
    "role",
    "steps",
    "then",
    "writes_files",
})
# step id started by dispatch from inside other steps, not by the workflow
REPAIR_STEP_ID: str = "repair"
_STEP_CONFIG_KEYS = frozenset({
    "accepts",
    "andon_when",
    "check_of",
    "conflict",
    "input_kind",
    "module",
    "recheck",
    "recover_template",
    "redo_on_conflict",
    "repair",
    "requires",
    "review",
    "template",
    "tier",
    "verify",
})
_SCOPE_GATE_KEYS = frozenset({"enabled", "hard_max_files", "max_files", "max_lines"})
_MILESTONE_CHAIN_KEYS = frozenset({
    "auto_develop",
    "child_priority",
    "enabled",
    "mode",
})
_MILESTONE_CHAIN_MODES = frozenset({"auto", "manual"})
_MILESTONE_CHILD_PRIORITIES = frozenset({"high", "low", "normal"})
_OBSERVE_KEYS = frozenset({
    "forge_max_consecutive_errors",
    "main_health",
    "max_api_calls",
    "stall_minutes",
    "systemic_min_issues",
    "systemic_window_minutes",
    "task_timeout_minutes",
    "workflows",
})
_SCOPE_SIZE_KEYS = frozenset({"max_concerns", "max_files"})
_ANDON_KEYS = frozenset({"agent_answer", "auto_answer", "diagnose", "on_raise"})
_ANDON_AGENT_ANSWER_KEYS = frozenset({"after_issue_edit"})
_API_BRAKE_KEYS = frozenset({"enabled", "min_remaining"})
_REPAIR_KEYS = frozenset({"max", "push"})
_REVIEW_KEYS = frozenset({
    "failure_status",
    "optional_variables",
    "role",
    "success_status",
    "template",
})
_TIER_KEYS = frozenset({"kind", "light_max_diff_lines"})
_METRICS_KEYS = frozenset({"cause_targets", "done_step", "repair_templates"})
_DERIVED_ALLOW_KEYS = frozenset({"ledger_globs"})

_CONFIG_ENV = env_vars.CONFIG
_CONFIG_FILENAME = "issuesmith.yaml"


def _reject_legacy_rule_id(value: str, *, field: str) -> str:
    new = legacy_rule_id_replacement(value)
    if new is not None:
        raise ConfigError(
            f"{field}: old rule id {value!r} is no longer accepted",
            hint=f"use {new!r} instead of {value!r}",
        )
    return value


# Path(__file__).resolve().parents[2] is the issuesmith repository root (package layout).
_PACKAGE_FILE = Path(__file__).resolve()


def _package_fallback_yaml() -> Path:
    return _PACKAGE_FILE.parents[2] / _CONFIG_FILENAME


# Host-specific repositories go in issuesmith.yaml ``supported_repos:``.
# The package default is empty (every cross-repo check is rejected until set).
_DEFAULT_SUPPORTED_REPOS: frozenset[str] = frozenset()

_DEFAULT_REL_PATHS: dict[str, str] = {
    "queue": "jobs/issuesmith-queue.jsonl",
    "queue_state": "logs/issuesmith-queue-state.json",
    "queue_lock": "logs/issuesmith-queue.lock",
    "seed": "configs/night-queue.yaml",
    "night_state": "logs/night-queue-state.json",
    "exec_jsonl": "jobs/exec.jsonl",
    "done_dir": "jobs/done",
    "quota_state": "jobs/quota-gate.json",
    "metrics": "jobs/metrics.jsonl",
    "worktrees_dir": ".claude/worktrees",
    "external_dir": ".claude/external",
    "workflow": "workflows/issuesmith/workflow.yml",
    "template_dir": "workflows/issuesmith",
    "engine_state": ".pipeline-state/issuesmith-engine.yml",
    "agent_skills": "~/.agents/skills",
}

_REMOVED_ENV_VARS: dict[str, str] = {
    "ISSUESMITH_QUEUE_DIR": "set paths.queue, paths.queue_state and paths.queue_lock in issuesmith.yaml",
    "METRICS_JSONL_PATH": "set paths.metrics in issuesmith.yaml",
    "AGENT_SKILLS_DIR": "set paths.agent_skills in issuesmith.yaml",
    "ISSUESMITH_ENGINE_WAIT_POLL_SEC": "the built-in default 60 s applies; unset it",
    "ISSUESMITH_ENGINE_WAIT_INTERVAL_SEC": "the built-in default 60 s applies; unset it",
    "ISSUESMITH_ENGINE_WAIT_MAX_SEC": "the built-in default 21600 s applies; unset it",
    "ISSUESMITH_FETCH_LOCK_WAIT": "the built-in default 30 s applies; unset it",
    "ISSUESMITH_FETCH_TIMEOUT_SEC": "the built-in default 300 s applies; unset it",
    "ISSUESMITH_PYTEST_TIMEOUT_SEC": "the built-in default 1500 s applies; unset it",
    "ISSUESMITH_TIMEOUT_SEC": "set engines.<role>.timeout_sec in issuesmith.yaml",
}


def _reject_removed_env() -> None:
    for name, remedy in _REMOVED_ENV_VARS.items():
        if env_vars.is_set(name):
            raise ConfigError(f"{name} is no longer read; {remedy}")


_PATHS_CONFIG_KEYS = frozenset(_DEFAULT_REL_PATHS) | frozenset({
    "concurrency",
    "lanes",
})

_DEFAULT_ENGINES: dict[str, dict[str, Any]] = {
    "design": {
        "heavy": [["claude", "claude-opus-4-6"], ["codex", "gpt-5.6-sol"]],
        "light": [["claude", "claude-sonnet-4-6"], ["codex", "gpt-5.5"]],
        "timeout_sec": 1800,
    },
    "implementation": {
        "heavy": [["claude", "claude-sonnet-4-6"], ["cursor", "auto"]],
        "timeout_sec": 3600,
    },
}


@dataclass(frozen=True)
class PathsConfig:
    queue: Path
    queue_state: Path
    queue_lock: Path
    seed: Path
    night_state: Path
    exec_jsonl: Path
    done_dir: Path
    quota_state: Path
    metrics: Path
    worktrees_dir: Path
    external_dir: Path
    workflow: Path
    template_dir: Path
    engine_state: Path
    agent_skills: Path
    lanes: Path | None = None
    concurrency: Path | None = None


_AUTO_ANSWER_MATCH_KEYS = frozenset({"rule_id"})
_MAIN_HEALTH_KEYS = frozenset({
    "base_branch", "command", "halt_on_red", "timeout_seconds", "worktree",
})
_OBSERVE_WORKFLOW_KEYS = frozenset({"label_namespace", "name"})
_ANDON_DIAGNOSE_KEYS = frozenset({
    "enabled", "handler", "on_proposal", "reuse_days", "role", "step",
})
_AUTO_ANSWER_RULE_KEYS = frozenset({
    "action", "match", "max_files", "max_per_issue", "name",
})


@dataclass(frozen=True)
class AutoAnswerRule:
    name: str
    match: Mapping[str, str]
    action: str
    max_per_issue: int = 1
    max_files: int = 5


@dataclass(frozen=True)
class AndonDiagnoseConfig:
    enabled: bool = False
    step: str = "diagnose"
    handler: str = "diagnose"
    reuse_days: int = 7
    role: str = "design"
    on_proposal: str | None = None


@dataclass(frozen=True)
class AndonAgentAnswerConfig:
    after_issue_edit: bool = False


@dataclass(frozen=True)
class AndonConfig:
    auto_answer: tuple[AutoAnswerRule, ...] = ()
    diagnose: AndonDiagnoseConfig = field(default_factory=AndonDiagnoseConfig)
    agent_answer: AndonAgentAnswerConfig = field(default_factory=AndonAgentAnswerConfig)
    on_raise: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoleConfig:
    heavy: tuple[tuple[str, str], ...]
    timeout_sec: float
    light: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True)
class ConcurrencyConfig:
    default: int
    per_engine: Mapping[str, int]
    # Requests started per dispatch tick (across engines). 1 keeps the historical one-per-tick pace.
    max_dispatch_per_tick: int = 1

    def limit(self, engine: str) -> int:
        return self.per_engine.get(engine, self.default)


@dataclass(frozen=True)
class MilestoneChainConfig:
    enabled: bool = False
    mode: str = "auto"
    child_priority: str = "normal"
    auto_develop: bool = True


@dataclass(frozen=True)
class PhaseConfig:
    name: str
    role: str
    entry_step: str
    handler: str = ""
    preconditions: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()
    writes_files: bool = True
    advance_when: tuple[str, ...] = ()
    # Steps of the phase in run order; empty means ``(entry_step,)`` (#4807).
    steps: tuple[str, ...] = ()
    # Phase started when this phase finishes; empty means unset.
    then: str = ""


@dataclass(frozen=True)
class RepairConfig:
    max: int = 3
    push: bool = False


@dataclass(frozen=True)
class TierConfig:
    kind: Literal["design_doc", "pr_diff"]
    light_max_diff_lines: int = 200


@dataclass(frozen=True)
class ReviewConfig:
    role: str
    template: str
    success_status: str
    failure_status: str
    optional_variables: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepConfig:
    module: str = ""
    template: str | None = None
    requires: tuple[str, ...] = ()
    input_kind: Literal["issue", "worktree", "artifact"] = "issue"
    requires_declared: bool = False
    recheck: tuple[str, ...] = ()
    accepts: tuple[str, ...] = ()
    andon_when: tuple[str, ...] = ()
    check_of: str | None = None
    conflict: Literal["reject"] | None = None
    redo_on_conflict: str | None = None
    repair: RepairConfig = field(default_factory=RepairConfig)
    review: ReviewConfig | None = None
    tier: TierConfig | None = None
    verify: Literal["design_doc"] | None = None
    recover_template: str | None = None


_DEFAULT_STEPS: dict[str, StepConfig] = {}

# PR diff scope gate defaults (#3178). Mirrored in issuesmith.yaml.
DEFAULT_FORBIDDEN_PR_PATHS: tuple[str, ...] = (
    "jobs/**",
    "logs/**",
    ".sessions/**",
    "*.jsonl",
    "*.pid",
    "*.lock",
)


@dataclass(frozen=True)
class ScopeGateConfig:
    """P0 allow_paths size gate (#3349)."""

    enabled: bool = True
    max_files: int = 80
    max_lines: int = 20_000
    hard_max_files: int = 200


@dataclass(frozen=True)
class ScopeSizeConfig:
    """B1 Issue size gate: limits read from the Issue's change table."""

    max_files: int = 8
    max_concerns: int = 4
    # Vocabulary of the host's Issue bodies, derived from the language pack
    # (``Config.language``). Kind words are matched case-insensitively.
    delete_words: tuple[str, ...] = EN.delete_words
    new_words: tuple[str, ...] = EN.new_words
    sub_plan_header: str = EN.sub_plan_header
    no_deps_word: str = EN.no_deps_word


@dataclass(frozen=True)
class MetricsConfig:
    """Rework metrics options (``issuesmith.yaml`` ``metrics:`` section, #4431)."""

    done_step: str | None = None
    repair_templates: tuple[str, ...] = ()
    cause_targets: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DerivedAllowConfig:
    """Derived allow_paths for newly failing tests in the requires loop (#3756).

    ``ledger_globs``: ratchet ledgers next to a newly failing test that repair may
    shrink (#4791). An empty tuple disables ledger derivation.
    """

    ledger_globs: tuple[str, ...] = ("tests/conventions/known_*.txt",)


@dataclass(frozen=True)
class MainHealthConfig:
    """Periodic base-branch test run (issuesmith.yaml observe.main_health:, #3664)."""

    worktree: Path
    command: tuple[str, ...]
    base_branch: str = "main"
    timeout_seconds: int = 1800
    halt_on_red: bool = True


@dataclass(frozen=True)
class ObserveWorkflowConfig:
    """Non-issuesmith workflow to monitor for dag_terminated (observe.workflows)."""

    name: str
    label_namespace: str


@dataclass(frozen=True)
class ObserveConfig:
    """Configuration for the observe layer (issuesmith.yaml observe: section)."""

    stall_minutes: int = 120
    task_timeout_minutes: int = 90
    systemic_min_issues: int = 2
    systemic_window_minutes: int = 60
    forge_max_consecutive_errors: int = 3
    max_api_calls: int = 8
    main_health: MainHealthConfig | None = None
    workflows: tuple[ObserveWorkflowConfig, ...] = ()


@dataclass(frozen=True)
class ApiBrakeConfig:
    """GitHub API rate-limit brake (issuesmith.yaml api_brake: section, #3769)."""

    enabled: bool = False
    min_remaining: int = 800  # 16% of 5000/h: stop before the shared PAT budget runs out


@dataclass(frozen=True)
class IssuesmithConfig:
    repo: str
    label_namespace: str
    timezone: str
    supported_repos: frozenset[str]
    root: Path
    paths: PathsConfig
    engines: Mapping[str, RoleConfig]
    concurrency: ConcurrencyConfig
    milestone_label: str | None = None
    milestone_chain: MilestoneChainConfig = field(default_factory=MilestoneChainConfig)
    phases: tuple[PhaseConfig, ...] = ()
    sections: Mapping[str, str] = field(default_factory=lambda: dict(EN.sections))
    sub_design_subsections: tuple[str, ...] = EN.sub_design_subsections
    steps: Mapping[str, StepConfig] = field(default_factory=lambda: dict(_DEFAULT_STEPS))
    forbidden_pr_paths: tuple[str, ...] = DEFAULT_FORBIDDEN_PR_PATHS
    forbidden_pr_paths_except: tuple[str, ...] = ()
    scope_gate: ScopeGateConfig = field(default_factory=ScopeGateConfig)
    scope_size: ScopeSizeConfig = field(default_factory=ScopeSizeConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    derived_allow: DerivedAllowConfig = field(default_factory=DerivedAllowConfig)
    terminal_labels: tuple[str, ...] = ()
    terminal_without_merge: tuple[str, ...] = ()
    observe: ObserveConfig = field(default_factory=ObserveConfig)
    api_brake: ApiBrakeConfig = field(default_factory=ApiBrakeConfig)
    language: LanguagePack = EN
    label_write_guard: Literal["warn", "enforce"] = "warn"
    merge_method: MergeMethod = DEFAULT_MERGE_METHOD
    pin_packages: tuple[str, ...] = ()
    andon: AndonConfig = field(default_factory=AndonConfig)
    path_env_prefixes: tuple[str, ...] = ()
    host_is_repo_checkout: bool = True
    target_remotes: Mapping[str, str] = field(default_factory=dict)
    line_configs: Mapping[str, Path] = field(default_factory=dict)

    def clone_url(self, target_repo: str) -> str:
        key = target_repo.strip()
        if key in self.target_remotes:
            return self.target_remotes[key]
        return f"https://github.com/{key}.git"

    def merges_without_pr(self, target_repo: str) -> bool:
        return target_repo.strip() in self.target_remotes

    def phase(self, name: str) -> PhaseConfig:
        for ph in self.phases:
            if ph.name == name:
                return ph
        raise KeyError(name)

    def phase_passes_through(self, phase_name: str, target_repo: str) -> bool:
        """True when ``phase.repos`` is set and ``target_repo`` is outside that list."""
        try:
            ph = self.phase(phase_name)
        except KeyError:
            return False
        if not ph.repos:
            return False
        repo = target_repo.strip() if target_repo else ""
        if not repo:
            return False
        return repo not in ph.repos

    def phase_for_handler(self, handler: str) -> str | None:
        for ph in self.phases:
            if ph.handler == handler:
                return ph.name
        return None

    def design_phase(self) -> PhaseConfig | None:
        design_phases = [ph for ph in self.phases if ph.role == "design"]
        if len(design_phases) > 1:
            raise ConfigError("multiple design phases declared")
        return design_phases[0] if design_phases else None

    def closing_phase(self) -> PhaseConfig | None:
        """Phase that closes the implementation line (merge or sole develop)."""
        fallback: PhaseConfig | None = None
        for ph in self.phases:
            if "closing_pr_exists" in ph.advance_when:
                return ph
            if ph.role == "implementation" and ph.writes_files:
                fallback = ph
        return fallback

    def _expand_label(self, label: str) -> str:
        if ":" in label:
            return label
        return f"{self.label_namespace}:{label}"

    def phase_labels(self, name: str) -> tuple[str, str, str]:
        ph = self.phase(name)
        ns = self.label_namespace
        return (
            f"{ns}:{ph.name}-ready",
            f"{ns}:{ph.name}-running",
            f"{ns}:{ph.name}-done",
        )

    def workflow_name(self) -> str:
        """ghdag workflow name for idempotency keys and ``--workflow``."""
        path = self.paths.workflow
        if path.is_file():
            text = read_user_text(
                path, what="paths.workflow file", error=ConfigError
            )
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError:
                data = None
            if isinstance(data, dict):
                name = data.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        return self.label_namespace

    def required_labels(self, name: str) -> frozenset[str]:
        ph = self.phase(name)
        return frozenset(self._expand_label(x) for x in ph.preconditions)

    def excluded_labels(self, name: str) -> frozenset[str]:
        ph = self.phase(name)
        return frozenset(self._expand_label(x) for x in ph.excludes)

    def is_milestone(self, labels: Sequence[str] | set[str]) -> bool:
        label = self.milestone_label
        if not label:
            return False
        return label in labels

    def split_phase(self) -> PhaseConfig:
        milestone = self.milestone_label
        if not milestone:
            raise ConfigError(
                "milestone_label is not configured",
                hint="set milestone_label in issuesmith.yaml",
            )
        for ph in self.phases:
            if milestone in self.required_labels(ph.name):
                return ph
        raise ConfigError(
            f"no phase lists {milestone!r} in preconditions",
            hint="add the milestone label to exactly one phase preconditions list",
        )

    def implementation_phase(self) -> PhaseConfig:
        milestone = self.milestone_label
        if not milestone:
            raise ConfigError(
                "milestone_label is not configured",
                hint="set milestone_label in issuesmith.yaml",
            )
        for ph in self.phases:
            if milestone in self.excluded_labels(ph.name):
                return ph
        raise ConfigError(
            f"no phase lists {milestone!r} in excludes",
            hint="add the milestone label to exactly one phase excludes list",
        )


_cached: IssuesmithConfig | None = None


def reset_config_cache() -> None:
    """Clear the get_config() cache (for tests)."""
    global _cached
    _cached = None


@contextmanager
def isolated_config_cache() -> Iterator[None]:
    """Run with an empty ``get_config()`` cache; restore the previous one on exit."""
    global _cached
    saved = _cached
    _cached = None
    try:
        yield
    finally:
        _cached = saved


def get_config() -> IssuesmithConfig:
    """Return cached IssuesmithConfig (loads once per process unless reset)."""
    global _cached
    if _cached is None:
        _cached = load_config()
    return _cached


def current_config_path() -> Path:
    """Absolute path of the config file ``load_config()`` would read."""
    resolved = _resolve_config_path(None)
    if resolved is None:
        load_config()  # raises the NOT_FOUND ConfigError
        raise AssertionError("unreachable")  # pragma: no cover
    return resolved.resolve()


def load_config(path: Path | None = None) -> IssuesmithConfig:
    """Load IssuesmithConfig.

    Resolution order for the config file:
      1. ``path`` argument
      2. env ``ISSUESMITH_CONFIG``
      3. ``issuesmith.yaml`` found by walking up from cwd
      4. ``Path(__file__).resolve().parents[2] / "issuesmith.yaml"`` (package repo root)

    There are no builtin phase defaults: when no file is found, or the file
    omits ``phases:``, ``_build_config`` raises ``ConfigError``.
    """
    resolved = _resolve_config_path(path)
    if resolved is None:
        raise ConfigError(
            f"no config file found: {_CONFIG_ENV} is unset, no {_CONFIG_FILENAME} "
            f"at or above {Path.cwd()}, and no package fallback at "
            f"{_package_fallback_yaml()}",
            code="NOT_FOUND",
            hint=f"set {_CONFIG_ENV} or create {_CONFIG_FILENAME} in the working directory",
        )
    try:
        data = _read_yaml(resolved)
        return _build_config(data, root=resolved.parent.resolve())
    except ConfigError as exc:
        raise ConfigError(
            f"{exc.message} (config: {resolved})",
            hint=exc.hint,
            code=exc.code,
        ) from exc


def _resolve_config_path(path: Path | None) -> Path | None:
    if path is not None:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(
                f"config file not found: {p}",
                code="NOT_FOUND",
                hint=f"create {p} or pass an existing issuesmith.yaml",
            )
        return p

    configured = env_vars.config_path()
    if configured:
        p = Path(configured)
        if not p.is_file():
            raise ConfigError(
                f"config file not found: {p}",
                code="NOT_FOUND",
                hint=f"{_CONFIG_ENV} points to {p}; set it to an existing issuesmith.yaml or unset it",
            )
        return p

    found = _find_upward(Path.cwd(), _CONFIG_FILENAME)
    if found is not None:
        return found

    fallback = _package_fallback_yaml()
    if fallback.is_file():
        return fallback
    return None


def _find_upward(start: Path, filename: str) -> Path | None:
    cur = start.resolve()
    for candidate in [cur, *cur.parents]:
        p = candidate / filename
        if p.is_file():
            return p
    return None


def _read_yaml(path: Path) -> dict[str, Any]:
    text = read_user_text(path, what="issuesmith config", error=ConfigError)
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line_hint = f"{path}:{mark.line + 1}"
        else:
            line_hint = str(path)
        raise ConfigError(
            f"invalid issuesmith config YAML: {path}",
            hint=line_hint,
        ) from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(
            "issuesmith config must be a mapping",
            hint=f"expected a mapping at {path}, got {type(raw).__name__}",
        )
    return raw


def _abs(root: Path, value: str | Path) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = root / p
    return p.resolve()


def _build_paths(raw: Mapping[str, Any] | None, root: Path) -> PathsConfig:
    if raw:
        _reject_unknown_keys(raw, _PATHS_CONFIG_KEYS, "paths")
    src = dict(_DEFAULT_REL_PATHS)
    if raw:
        for key in _DEFAULT_REL_PATHS:
            if key in raw and raw[key] is not None:
                src[key] = _as_str(raw[key], f"paths.{key}", expected="a path")
    resolved = {k: _abs(root, v) for k, v in src.items()}
    lanes: Path | None = None
    if raw and raw.get("lanes") is not None:
        lanes = _abs(root, _as_str(raw["lanes"], "paths.lanes", expected="a path"))
    concurrency: Path | None = None
    if raw and raw.get("concurrency") is not None:
        concurrency = _abs(root, _as_str(raw["concurrency"], "paths.concurrency", expected="a path"))
    return PathsConfig(**resolved, lanes=lanes, concurrency=concurrency)


_CONCURRENCY_OVERLAY_KEYS = frozenset({
    "default", "per_engine", "max_dispatch_per_tick",
})


def _load_concurrency_overlay(path: Path | None) -> dict[str, Any]:
    """Read and validate ``paths.concurrency``; return only keys present in the file."""
    if path is None or not path.is_file():
        return {}
    text = read_user_text(path, what="paths.concurrency file", error=ConfigError)
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"paths.concurrency {path}: invalid YAML: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"paths.concurrency {path}: must be a mapping")
    _reject_unknown_keys(raw, _CONCURRENCY_OVERLAY_KEYS, f"paths.concurrency {path}")
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if key == "per_engine":
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"paths.concurrency {path}: per_engine must be a mapping"
                )
            per_engine: dict[str, int] = {}
            for eng, limit in val.items():
                if isinstance(limit, bool) or not isinstance(limit, int):
                    raise ConfigError(
                        f"paths.concurrency {path}: per_engine[{eng!r}] must be an integer"
                    )
                per_engine[str(eng)] = limit
            out["per_engine"] = per_engine
        elif key in ("default", "max_dispatch_per_tick"):
            if isinstance(val, bool) or not isinstance(val, int):
                raise ConfigError(
                    f"paths.concurrency {path}: {key} must be an integer"
                )
            out[key] = val
    return out


def _merge_concurrency_yaml(
    base: Mapping[str, Any], overlay: Mapping[str, Any]
) -> dict[str, Any]:
    if not base and not overlay:
        return {}
    merged = dict(base)
    if not overlay:
        return merged
    if "per_engine" in overlay:
        per_engine = dict(merged.get("per_engine") or {})
        per_engine.update(dict(overlay["per_engine"]))
        merged["per_engine"] = per_engine
    for key in ("default", "max_dispatch_per_tick"):
        if key in overlay:
            merged[key] = overlay[key]
    return merged


_LEGACY_ENGINE_KEYS = ("allowed", "default_model", "light_model")
_ROUTE_EXAMPLE = "heavy: [[claude, <model>], ...]"


def _parse_route_pairs(raw: Any, role: str, key: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ConfigError(f"engines.{role}.{key} must be a non-empty list of [engine, model] pairs")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ConfigError(
                f"engines.{role}.{key} entries must be [engine, model] pairs with two non-empty strings"
            )
        engine = _as_str(item[0], f"engines.{role}.{key}[{i}][0]", expected="an engine name").strip()
        model = _as_str(item[1], f"engines.{role}.{key}[{i}][1]", expected="a model name").strip()
        if not engine or not model:
            raise ConfigError(
                f"engines.{role}.{key} entries must be [engine, model] pairs with two non-empty strings"
            )
        if engine in seen:
            raise ConfigError(f"engines.{role}.{key} contains duplicate engine: {engine!r}")
        seen.add(engine)
        pairs.append((engine, model))
    return tuple(pairs)


def _build_role(raw: Mapping[str, Any], role: str) -> RoleConfig:
    for old_key in _LEGACY_ENGINE_KEYS:
        if old_key in raw:
            raise ConfigError(
                f"engines.{role}.{old_key} was removed; use {_ROUTE_EXAMPLE} "
                f"(optional light: [[engine, model], ...])"
            )
    if "heavy" not in raw:
        raise ConfigError(f"engines.{role}.heavy is required ({_ROUTE_EXAMPLE})")
    heavy = _parse_route_pairs(raw["heavy"], role, "heavy")
    light: tuple[tuple[str, str], ...] | None
    if "light" in raw and raw["light"] is not None:
        light = _parse_route_pairs(raw["light"], role, "light")
        heavy_engines = {engine for engine, _ in heavy}
        for engine, _ in light:
            if engine not in heavy_engines:
                raise ConfigError(
                    f"engines.{role}.light engine {engine!r} is not present in engines.{role}.heavy"
                )
    else:
        light = None
    raw_timeout = raw.get("timeout_sec")
    timeout = 0.0 if raw_timeout is None else _as_float(raw_timeout, f"engines.{role}.timeout_sec")
    return RoleConfig(heavy=heavy, light=light, timeout_sec=timeout)


def _build_engines(raw: Mapping[str, Any] | None) -> dict[str, RoleConfig]:
    base = {k: dict(v) for k, v in _DEFAULT_ENGINES.items()}
    if raw:
        for role, conf in raw.items():
            if not isinstance(conf, Mapping):
                raise ConfigError(
                    f"engines.{role} must be a mapping, got {type(conf).__name__}"
                )
            for old_key in _LEGACY_ENGINE_KEYS:
                if old_key in conf:
                    raise ConfigError(
                        f"engines.{role}.{old_key} was removed; use {_ROUTE_EXAMPLE} "
                        f"(optional light: [[engine, model], ...])"
                    )
            _reject_unknown_keys(conf, _ENGINE_ROLE_KEYS, f"engines.{role}")
            merged = dict(base.get(str(role), {}))
            merged.update(conf)
            if "heavy" in conf and "light" not in conf:
                merged.pop("light", None)
            base[str(role)] = merged
    return {role: _build_role(conf, role) for role, conf in base.items()}


def _build_concurrency(raw: Mapping[str, Any] | None) -> ConcurrencyConfig:
    if raw:
        _reject_unknown_keys(raw, _CONCURRENCY_OVERLAY_KEYS, "concurrency")
    if not raw:
        return ConcurrencyConfig(default=1, per_engine={})
    default_raw = raw.get("default")
    default = 1 if default_raw is None else _as_int(default_raw, "concurrency.default")
    per_raw = raw.get("per_engine")
    if per_raw is None:
        per_raw = {}
    elif not isinstance(per_raw, Mapping):
        raise ConfigError(
            "concurrency.per_engine must be a mapping",
            hint=(
                "expected a mapping of engine name to integer, "
                f"got {type(per_raw).__name__}: {per_raw!r}"
            ),
        )
    per_engine = {
        str(k): _as_int(v, f"concurrency.per_engine.{k}")
        for k, v in dict(per_raw).items()
    }
    mdpt_raw = raw.get("max_dispatch_per_tick")
    mdpt = 1 if mdpt_raw is None else _as_int(mdpt_raw, "concurrency.max_dispatch_per_tick")
    max_dispatch_per_tick = max(1, mdpt)
    return ConcurrencyConfig(
        default=default,
        per_engine=per_engine,
        max_dispatch_per_tick=max_dispatch_per_tick,
    )


def _build_milestone_label(raw: Mapping[str, Any]) -> str | None:
    if "milestone_label" not in raw:
        return None
    value = raw.get("milestone_label")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            "milestone_label must be a non-empty string",
            hint="set milestone_label to a non-empty issue label string, or omit the key",
        )
    return value.strip()


def _build_milestone_chain(raw: Mapping[str, Any] | None) -> MilestoneChainConfig:
    if not raw:
        return MilestoneChainConfig()
    _reject_unknown_keys(raw, _MILESTONE_CHAIN_KEYS, "milestone_chain")
    child_priority = str(raw.get("child_priority") or "normal")
    if child_priority not in _MILESTONE_CHILD_PRIORITIES:
        raise ConfigError(
            f"milestone_chain.child_priority must be one of"
            f" {sorted(_MILESTONE_CHILD_PRIORITIES)}, got {child_priority!r}",
            code="INVALID_VALUE",
            hint="Allowed: high, low, normal",
        )
    mode = str(raw.get("mode", "auto"))
    if mode not in _MILESTONE_CHAIN_MODES:
        raise ConfigError(
            f"milestone_chain.mode must be one of {sorted(_MILESTONE_CHAIN_MODES)}, got {mode!r}",
            code="INVALID_VALUE",
            hint="Allowed: auto, manual",
        )
    return MilestoneChainConfig(
        enabled=_as_bool(raw.get("enabled", False), "milestone_chain.enabled"),
        mode=mode,
        child_priority=child_priority,
        auto_develop=_as_bool(raw.get("auto_develop", True), "milestone_chain.auto_develop"),
    )


def _validate_split_settings(cfg: IssuesmithConfig) -> None:
    label = cfg.milestone_label
    chain = cfg.milestone_chain
    split_ph: PhaseConfig | None = None
    if label:
        try:
            split_ph = cfg.split_phase()
        except ConfigError:
            split_ph = None
    has_split = split_ph is not None

    if label and not has_split:
        raise ConfigError(
            f"milestone_label {label!r} is set but no phase lists it in preconditions (split phase)",
            hint=f"add {label!r} to the split phase preconditions, or remove milestone_label",
        )
    if label and has_split and not chain.enabled and chain.mode == "auto":
        assert split_ph is not None
        raise ConfigError(
            f"milestone_label {label!r} and split phase {split_ph.name!r} are set but"
            " milestone_chain.enabled is false, so nothing starts the split",
            hint=(
                "set milestone_chain.enabled: true, set milestone_chain.mode: manual,"
                " or remove milestone_label"
            ),
        )
    if chain.enabled and not label:
        raise ConfigError(
            "milestone_chain.enabled is true but milestone_label is not set",
            hint="set milestone_label and a split phase, or set milestone_chain.enabled: false",
        )
    if chain.enabled and chain.mode == "manual":
        raise ConfigError(
            "milestone_chain.enabled is true but milestone_chain.mode is manual",
            hint="remove milestone_chain.mode, or set milestone_chain.enabled: false",
        )


def _label_list(raw: Any, *, field: str, index: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            f"phases[{index}].{field} must be a list of strings",
            hint="expected a list of strings",
        )
    return _str_items(raw, f"phases[{index}].{field}", expected="a label")


def _build_phases(
    raw: Any,
    *,
    known_repos: frozenset[str],
) -> tuple[PhaseConfig, ...]:
    if raw is None:
        raise ConfigError("phases must be declared")
    if not isinstance(raw, list):
        raise ConfigError(
            "phases must be a list of mappings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    from issuesmith.preconditions import PRECONDITION_REGISTRY, external_reference_valid

    phases: list[PhaseConfig] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ConfigError(
                f"phases[{i}] must be a mapping",
                hint=f"expected a mapping, got {type(item).__name__}",
            )
        _reject_unknown_keys(item, _PHASE_KEYS, f"phases[{i}]")
        name = item.get("name")
        role = item.get("role")
        entry_step = item.get("entry_step")
        if not name or not role or not entry_step:
            raise ConfigError(
                f"phases[{i}] requires non-empty name, role, and entry_step",
                hint="set non-empty name, role, and entry_step",
            )
        name = _as_str(name, f"phases[{i}].name", expected="a phase name")
        role = _as_str(role, f"phases[{i}].role", expected="a role name")
        entry_step = _as_str(entry_step, f"phases[{i}].entry_step", expected="a step id")
        handler_raw = item.get("handler")
        handler = (
            _as_str(handler_raw, f"phases[{i}].handler", expected="a handler name").strip()
            if handler_raw
            else ""
        )
        if not handler:
            raise ConfigError(f"phases[{i}].handler is required")
        preconditions = _label_list(item.get("preconditions"), field="preconditions", index=i)
        excludes = _label_list(item.get("excludes"), field="excludes", index=i)
        repos_raw = item.get("repos")
        if repos_raw is None:
            repos: tuple[str, ...] = ()
        elif isinstance(repos_raw, list):
            repos = _str_items(repos_raw, f"phases[{i}].repos", expected="owner/name")
            for value in repos:
                if value not in known_repos:
                    raise ConfigError(
                        f"phases[{i}].repos has unknown repo {value!r}",
                        hint="add it to supported_repos",
                    )
        else:
            raise ConfigError(
                f"phases[{i}].repos must be a list of strings",
                hint="expected a list of strings",
            )
        writes_files = _as_bool(item.get("writes_files", True), f"phases[{i}].writes_files")
        advance_when = _label_list(item.get("advance_when"), field="advance_when", index=i)
        for pred in advance_when:
            if ":" in pred:
                if not external_reference_valid(pred):
                    raise ConfigError(
                        f"phases[{i}].advance_when has invalid external reference {pred!r}"
                    )
            elif pred not in PRECONDITION_REGISTRY:
                raise ConfigError(
                    f"phases[{i}].advance_when references unknown predicate {pred!r}"
                )
        raw_steps = item.get("steps")
        if raw_steps is None:
            steps: tuple[str, ...] = ()
        elif isinstance(raw_steps, list):
            steps = _str_items(raw_steps, f"phases[{i}].steps", expected="a step id")
        else:
            raise ConfigError(
                f"phases[{i}].steps must be a list of step ids",
                hint="expected a list of step ids",
            )
        then_raw = item.get("then")
        if then_raw is None:
            then = ""
        elif isinstance(then_raw, str):
            then = then_raw.strip()
        else:
            raise ConfigError(f"phases[{i}].then must be a phase name")
        phases.append(
            PhaseConfig(
                name=str(name),
                role=str(role),
                entry_step=str(entry_step),
                handler=handler,
                preconditions=preconditions,
                excludes=excludes,
                repos=repos,
                writes_files=writes_files,
                advance_when=advance_when,
                steps=steps,
                then=then,
            )
        )
    if not phases:
        raise ConfigError(
            "phases must not be empty",
            hint="declare at least one phase",
        )
    seen_names: set[str] = set()
    for phase in phases:
        if phase.name in seen_names:
            raise ConfigError(f"phases: duplicate name {phase.name!r}")
        seen_names.add(phase.name)
    owner: dict[str, str] = {}
    for phase in phases:
        for step in phase.steps or (phase.entry_step,):
            if step in owner and owner[step] != phase.name:
                raise ConfigError(
                    f"step {step!r} is declared by phases {owner[step]!r} and {phase.name!r}"
                )
            owner[step] = phase.name
    names = {phase.name for phase in phases}
    for i, phase in enumerate(phases):
        if not phase.then:
            continue
        if phase.then == phase.name:
            raise ConfigError(
                f"phases[{i}].then must name another phase, not itself ({phase.name!r})"
            )
        if phase.then not in names:
            raise ConfigError(
                f"phases[{i}].then references unknown phase {phase.then!r}",
                hint="set then to the name of a declared phase",
            )
    return tuple(phases)


def _build_label_write_guard(raw: Any) -> Literal["warn", "enforce"]:
    if raw is None:
        return "warn"
    if raw == "warn" or raw == "enforce":
        return raw
    raise ConfigError(f"label_write_guard must be 'warn' or 'enforce', got {raw!r}")


def _build_merge_method(raw: Any) -> MergeMethod:
    if raw is None:
        return DEFAULT_MERGE_METHOD
    if raw in MERGE_METHODS:
        return raw
    allowed = ", ".join(repr(method) for method in MERGE_METHODS)
    raise ConfigError(f"merge_method must be one of {allowed}, got {raw!r}")


def _build_host_is_repo_checkout(raw: object) -> bool:
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"host_is_repo_checkout must be true or false, got {raw!r}")


_SSH_REMOTE_RE = re.compile(r"^[^/]+@[^/:]+:")


def _target_remote_is_url(value: str) -> bool:
    if "://" in value:
        return True
    return _SSH_REMOTE_RE.match(value) is not None


def _build_line_configs(raw: object, *, root: Path) -> dict[str, Path]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError("line_configs must be a mapping")
    out: dict[str, Path] = {}
    for key, val in raw.items():
        workflow = str(key).strip()
        if not workflow:
            raise ConfigError("line_configs keys must be non-empty workflow names")
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(f"line_configs[{workflow!r}] must be a path string")
        path = Path(val.strip())
        if not path.is_absolute():
            path = root / path
        resolved = path.resolve()
        if not resolved.is_file():
            raise ConfigError(
                f"line_configs[{workflow!r}] does not exist: {resolved}",
                hint=f"create the file or fix line_configs.{workflow} in issuesmith.yaml",
            )
        out[workflow] = resolved
    return out


def _build_target_remotes(
    raw: object,
    *,
    supported: frozenset[str],
    root: Path,
) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError("target_remotes must be a mapping")
    out: dict[str, str] = {}
    for key, val in raw.items():
        repo_key = str(key).strip()
        if repo_key not in supported:
            raise ConfigError(
                f"target_remotes key {repo_key!r} is not in supported_repos"
            )
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(f"target_remotes[{repo_key!r}] must be a non-empty string")
        raw_value = val.strip()
        if _target_remote_is_url(raw_value):
            resolved = raw_value
        else:
            path = Path(raw_value)
            if not path.is_absolute():
                path = root / path
            resolved = str(path.resolve())
        out[repo_key] = resolved
    return out


_LEGACY_SCOPE_SIZE_VOCAB: tuple[str, ...] = (
    "delete_words", "new_words", "sub_plan_header", "no_deps_word",
)


def _legacy_vocab_keys(data: Mapping[str, Any]) -> list[str]:
    keys = [k for k in ("sections", "sub_design_subsections") if data.get(k) is not None]
    scope_size_raw = data.get("scope_size")
    if isinstance(scope_size_raw, Mapping):
        keys += [f"scope_size.{k}" for k in _LEGACY_SCOPE_SIZE_VOCAB if k in scope_size_raw]
    return keys


def _reject_legacy_vocab_keys(data: Mapping[str, Any]) -> None:
    for key in _legacy_vocab_keys(data):
        raise ConfigError(
            f"issuesmith.yaml: {key} is no longer supported; "
            "set it in the language_pack file"
        )


def _build_language(data: Mapping[str, Any], *, root: Path) -> LanguagePack:
    """Resolve ``Config.language``: ``language_pack`` file when set, else EN."""
    _reject_legacy_vocab_keys(data)
    pack_raw = data.get("language_pack")
    if pack_raw is not None:
        if not isinstance(pack_raw, str) or not pack_raw.strip():
            raise ConfigError("language_pack must be a path string")
        return load_language_pack(_abs(root, pack_raw.strip()))
    return EN


def _build_repair(raw: Any, step_id: str) -> RepairConfig:
    defaults = RepairConfig()
    if raw is None:
        return defaults
    if not isinstance(raw, Mapping):
        raise ConfigError(f"steps.{step_id}.repair must be a mapping")
    _reject_unknown_keys(raw, _REPAIR_KEYS, f"steps.{step_id}.repair")
    max_val = defaults.max
    push_val = defaults.push
    if "max" in raw:
        max_raw = raw["max"]
        if isinstance(max_raw, bool) or not isinstance(max_raw, int):
            raise ConfigError(f"steps.{step_id}.repair.max must be a non-negative int")
        if max_raw < 0:
            raise ConfigError(f"steps.{step_id}.repair.max must be >= 0")
        max_val = max_raw
    if "push" in raw:
        push_raw = raw["push"]
        if not isinstance(push_raw, bool):
            raise ConfigError(f"steps.{step_id}.repair.push must be a bool")
        push_val = push_raw
    return RepairConfig(max=max_val, push=push_val)


def _build_review(raw: Any, step_id: str) -> ReviewConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError(f"steps.{step_id}.review must be a mapping")
    required = ("role", "template", "success_status", "failure_status")
    for key in required:
        if key not in raw:
            raise ConfigError(f"steps.{step_id}.review.{key} is required")
    _reject_unknown_keys(raw, _REVIEW_KEYS, f"steps.{step_id}.review")
    optional_raw = raw.get("optional_variables", [])
    if not isinstance(optional_raw, list) or any(
        not isinstance(v, str) or not v.strip() for v in optional_raw
    ):
        raise ConfigError(
            f"steps.{step_id}.review.optional_variables must be a list of non-empty strings"
        )
    return ReviewConfig(
        role=_as_str(raw["role"], f"steps.{step_id}.review.role", expected="a role name"),
        template=_as_str(raw["template"], f"steps.{step_id}.review.template", expected="a template name"),
        success_status=_as_str(
            raw["success_status"], f"steps.{step_id}.review.success_status", expected="a status string"
        ),
        failure_status=_as_str(
            raw["failure_status"], f"steps.{step_id}.review.failure_status", expected="a status string"
        ),
        optional_variables=tuple(optional_raw),
    )


def _build_tier(raw: Any, step_id: str) -> TierConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError(f"steps.{step_id}.tier must be a mapping")
    _reject_unknown_keys(raw, _TIER_KEYS, f"steps.{step_id}.tier")
    kind_raw = raw.get("kind")
    kind = (
        _as_str(kind_raw, f"steps.{step_id}.tier.kind", expected="design_doc or pr_diff")
        if kind_raw is not None
        else ""
    )
    if kind == "design_doc":
        tier_kind: Literal["design_doc", "pr_diff"] = "design_doc"
    elif kind == "pr_diff":
        tier_kind = "pr_diff"
    else:
        raise ConfigError(
            f"steps.{step_id}.tier kind must be 'design_doc' or 'pr_diff', got {kind!r}"
        )
    light_max = raw.get("light_max_diff_lines", 200)
    if not isinstance(light_max, int) or isinstance(light_max, bool) or light_max < 1:
        raise ConfigError(
            f"steps.{step_id}.tier light_max_diff_lines must be an integer >= 1,"
            f" got {light_max!r}"
        )
    return TierConfig(kind=tier_kind, light_max_diff_lines=light_max)


_UNKNOWN_GATE_HINT_SUFFIX = "; or module.path:ATTR"


def _unknown_gate_hint_full() -> str:
    return f"{unknown_gate_hint()}{_UNKNOWN_GATE_HINT_SUFFIX}"


def _validate_step_gate_ref(gate_id: str, key_path: str) -> None:
    if gate_id in BUILTIN_GATE_RULE_PREFIXES:
        return
    if EXTERNAL_GATE_REF_RE.fullmatch(gate_id):
        return
    raise ConfigError(
        f"{key_path}: unknown gate id {gate_id!r}",
        code="CONFIG_UNKNOWN_GATE",
        hint=_unknown_gate_hint_full(),
    )


def _validate_step_gate_list(
    gate_ids: Sequence[str], step_id: str, field: str
) -> None:
    for gate_id in gate_ids:
        _validate_step_gate_ref(gate_id, f"steps.{step_id}.{field}")


def _merged_rule_prefixes_for_step(
    requires: tuple[str, ...],
    recheck: tuple[str, ...],
    accepts: tuple[str, ...],
) -> frozenset[str]:
    prefixes: set[str] = set()
    for gate_id in (*requires, *recheck, *accepts):
        if ":" in gate_id:
            continue
        gate_prefixes = BUILTIN_GATE_RULE_PREFIXES.get(gate_id)
        if gate_prefixes is not None:
            prefixes.update(gate_prefixes)
    return frozenset(prefixes)


def _validate_andon_when(
    step_id: str,
    andon_when: tuple[str, ...],
    requires: tuple[str, ...],
    recheck: tuple[str, ...],
    accepts: tuple[str, ...],
) -> None:
    if not andon_when:
        return
    all_gates = (*requires, *recheck, *accepts)
    has_external = any(":" in gate_id for gate_id in all_gates)
    allowed = _merged_rule_prefixes_for_step(requires, recheck, accepts)

    for rule_id in andon_when:
        dot = rule_id.find(".")
        if dot <= 0 or dot == len(rule_id) - 1:
            raise ConfigError(
                f"steps.{step_id}.andon_when: invalid rule id {rule_id!r}",
                hint="rule ids must be PREFIX.name with non-empty prefix and name",
            )
        if has_external:
            continue
        prefix = rule_id[:dot]
        if not all_gates:
            raise ConfigError(
                f"steps.{step_id}.andon_when: rule id {rule_id!r} does not match"
                " any gate on this step",
                hint="rule id prefixes this step can report: (none, the step declares no gates)",
            )
        if prefix not in allowed:
            sorted_allowed = ", ".join(sorted(allowed))
            raise ConfigError(
                f"steps.{step_id}.andon_when: rule id {rule_id!r} does not match"
                " any gate on this step",
                hint=f"rule id prefixes this step can report: {sorted_allowed}",
            )


def _build_step_verify(raw: Any, step_id: str) -> Literal["design_doc"] | None:
    if raw is None:
        return None
    verify = _as_str(raw, f"steps.{step_id}.verify", expected="design_doc")
    if verify != "design_doc":
        raise ConfigError(
            f"steps.{step_id}.verify must be 'design_doc', got {verify!r}"
        )
    return "design_doc"


def _build_steps(raw: Mapping[str, Any] | None) -> dict[str, StepConfig]:
    steps = dict(_DEFAULT_STEPS)
    if not raw:
        return steps
    _valid_input_kinds = {"issue", "worktree", "artifact"}
    for step_id, conf in raw.items():
        if not isinstance(conf, Mapping):
            raise ConfigError(
                f"steps.{step_id} must be a mapping",
                hint=f"expected a mapping, got {type(conf).__name__}",
            )
        _reject_unknown_keys(conf, _STEP_CONFIG_KEYS, f"steps.{step_id}")
        module_raw = conf.get("module")
        # module is optional: absent/empty means LLM-only step (run via engine run-guarded)
        module = (
            _as_str(module_raw, f"steps.{step_id}.module", expected="a module path").strip()
            if module_raw is not None and module_raw != ""
            else ""
        )
        template_raw = conf.get("template")
        template = (
            None
            if template_raw is None
            else _as_str(template_raw, f"steps.{step_id}.template", expected="a template name")
        )

        # requires / input_kind are optional (backward compat). Builtin gate ids, external
        # refs (shape only), and andon_when prefixes are validated here without importing
        # ``issuesmith.gates``. Registry resolution and input_kind pairing stay in
        # ``issuesmith.gates.validate_step_requires`` (doctor / dispatch / config show).
        requires: tuple[str, ...] = ()
        requires_declared: bool = False
        input_kind: str = "issue"
        if "requires" in conf:
            requires_raw = conf["requires"]
            if not isinstance(requires_raw, list):
                raise ConfigError(f"steps.{step_id}.requires must be a list")
            requires = tuple(
                _as_str(g, f"steps.{step_id}.requires[{j}]", expected="a gate id")
                for j, g in enumerate(requires_raw)
            )
            requires_declared = True
        if "input_kind" in conf:
            input_kind = _as_str(
                conf["input_kind"],
                f"steps.{step_id}.input_kind",
                expected=f"one of {sorted(_valid_input_kinds)}",
            )
            if input_kind not in _valid_input_kinds:
                raise ConfigError(
                    f"steps.{step_id}.input_kind must be one of"
                    f" {sorted(_valid_input_kinds)}, got {input_kind!r}"
                )
        recheck: tuple[str, ...] = ()
        if "recheck" in conf:
            recheck_raw = conf["recheck"]
            if not isinstance(recheck_raw, list):
                raise ConfigError(f"steps.{step_id}.recheck must be a list")
            recheck = tuple(
                _as_str(g, f"steps.{step_id}.recheck[{j}]", expected="a gate id")
                for j, g in enumerate(recheck_raw)
            )
        accepts: tuple[str, ...] = ()
        if "accepts" in conf:
            accepts_raw = conf["accepts"]
            if not isinstance(accepts_raw, list):
                raise ConfigError(f"steps.{step_id}.accepts must be a list")
            accepts = tuple(
                _as_str(x, f"steps.{step_id}.accepts[{j}]", expected="a gate id")
                for j, x in enumerate(accepts_raw)
            )
        andon_when: tuple[str, ...] = ()
        if "andon_when" in conf:
            andon_raw = conf["andon_when"]
            if not isinstance(andon_raw, list):
                raise ConfigError(f"steps.{step_id}.andon_when must be a list")
            andon_when = tuple(
                _reject_legacy_rule_id(
                    _as_str(x, f"steps.{step_id}.andon_when[{j}]", expected="a rule id"),
                    field=f"steps.{step_id}.andon_when",
                )
                for j, x in enumerate(andon_raw)
            )

        _validate_step_gate_list(requires, str(step_id), "requires")
        _validate_step_gate_list(recheck, str(step_id), "recheck")
        _validate_step_gate_list(accepts, str(step_id), "accepts")
        _validate_andon_when(
            str(step_id), andon_when, requires, recheck, accepts
        )

        repair = _build_repair(conf.get("repair"), str(step_id))
        review = _build_review(conf.get("review"), str(step_id))
        if ("review" in requires or "review" in accepts or "review" in recheck) and review is None:
            raise ConfigError(
                f"steps.{step_id}: gate 'review' requires steps.{step_id}.review"
            )

        tier: TierConfig | None = None
        if "tier" in conf:
            tier = _build_tier(conf.get("tier"), str(step_id))
        verify: Literal["design_doc"] | None = None
        if "verify" in conf:
            verify = _build_step_verify(conf.get("verify"), str(step_id))

        recover_template: str | None = None
        if "recover_template" in conf:
            recover_raw = conf["recover_template"]
            if not isinstance(recover_raw, str) or not recover_raw.strip():
                raise ConfigError(
                    f"steps.{step_id}.recover_template must be a non-empty string"
                )
            recover_template = str(recover_raw)

        redo_on_conflict: str | None = None
        if "redo_on_conflict" in conf:
            redo_raw = conf["redo_on_conflict"]
            if not isinstance(redo_raw, str):
                raise ConfigError(
                    f"steps.{step_id}.redo_on_conflict must be a non-empty string"
                )
            redo_stripped = redo_raw.strip()
            if not redo_stripped:
                raise ConfigError(
                    f"steps.{step_id}.redo_on_conflict must be a non-empty string"
                )
            redo_on_conflict = redo_stripped

        check_of: str | None = None
        if "check_of" in conf:
            check_raw = conf["check_of"]
            if not isinstance(check_raw, str):
                raise ConfigError(
                    f"steps.{step_id}.check_of must be a non-empty string"
                )
            check_stripped = check_raw.strip()
            if not check_stripped:
                raise ConfigError(
                    f"steps.{step_id}.check_of must be a non-empty string"
                )
            check_of = check_stripped

        if "repair" in conf and check_of is None:
            raise ConfigError(
                f"steps.{step_id}.repair needs steps.{step_id}.check_of",
                hint=(
                    "repair is used only by a step with check_of (the redo path). "
                    f"Remove steps.{step_id}.repair, or move the gates to a step with "
                    "check_of and add a redo: entry to the workflow."
                ),
            )

        conflict: Literal["reject"] | None = None
        if "conflict" in conf:
            conflict_raw = conf["conflict"]
            if conflict_raw != "reject":
                raise ConfigError(
                    f"steps.{step_id}.conflict must be 'reject', got {conflict_raw!r}"
                )
            conflict = "reject"

        if redo_on_conflict and conflict is not None:
            raise ConfigError(
                f"steps.{step_id} must not set both redo_on_conflict and conflict"
            )

        steps[str(step_id)] = StepConfig(
            module=module,
            template=template,
            requires=requires,
            input_kind=input_kind,  # type: ignore[arg-type]
            requires_declared=requires_declared,
            recheck=recheck,
            accepts=accepts,
            andon_when=andon_when,
            check_of=check_of,
            conflict=conflict,
            redo_on_conflict=redo_on_conflict,
            repair=repair,
            review=review,
            tier=tier,
            verify=verify,
            recover_template=recover_template,
        )
    _validate_redo_on_conflict_refs(steps)
    _validate_check_of_refs(steps)
    return steps


def _validate_redo_on_conflict_refs(steps: dict[str, StepConfig]) -> None:
    for step_id, conf in steps.items():
        target = conf.redo_on_conflict
        if target is None:
            continue
        if target == step_id:
            raise ConfigError(
                f"steps.{step_id}.redo_on_conflict must not reference itself ({target!r})"
            )
        target_conf = steps.get(target)
        if target_conf is None:
            raise ConfigError(
                f"steps.{step_id}.redo_on_conflict references unknown step {target!r}"
            )
        if not target_conf.module:
            raise ConfigError(
                f"steps.{step_id}.redo_on_conflict references step {target!r} "
                f"with no module"
            )


def _validate_check_of_refs(steps: dict[str, StepConfig]) -> None:
    for step_id, conf in steps.items():
        target = conf.check_of
        if target is None:
            continue
        if target == step_id:
            raise ConfigError(
                f"steps.{step_id}.check_of must not reference itself ({target!r})"
            )
        if target not in steps:
            raise ConfigError(
                f"steps.{step_id}.check_of references unknown step {target!r}"
            )


def _build_forbidden_pr_paths(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_FORBIDDEN_PR_PATHS
    if not isinstance(raw, list):
        raise ConfigError(
            "forbidden_pr_paths must be a list of strings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    return tuple(str(x) for x in raw)


def _build_forbidden_pr_paths_except(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "forbidden_pr_paths_except must be a list of strings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    return tuple(str(x) for x in raw)


def _build_scope_gate(raw: Mapping[str, Any] | None) -> ScopeGateConfig:
    defaults = ScopeGateConfig()
    if raw:
        _reject_unknown_keys(raw, _SCOPE_GATE_KEYS, "scope_gate")
    if not raw:
        return defaults
    return ScopeGateConfig(
        enabled=_as_bool(raw.get("enabled", defaults.enabled), "scope_gate.enabled"),
        max_files=_as_int(raw.get("max_files", defaults.max_files), "scope_gate.max_files"),
        max_lines=_as_int(raw.get("max_lines", defaults.max_lines), "scope_gate.max_lines"),
        hard_max_files=_as_int(
            raw.get("hard_max_files", defaults.hard_max_files),
            "scope_gate.hard_max_files",
        ),
    )


def _build_terminal_labels(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "terminal_labels must be a list of strings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    return tuple(
        _as_str(x, f"terminal_labels[{i}]", expected="a label") for i, x in enumerate(raw)
    )


def _build_path_env_prefixes(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "path_env_prefixes must be a list of strings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    return tuple(str(x) for x in raw)


def _build_terminal_without_merge(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "terminal_without_merge must be a list of strings",
            hint=f"expected a list, got {type(raw).__name__}",
        )
    return tuple(str(x) for x in raw)


def _build_scope_size(
    raw: Mapping[str, Any] | None, language: LanguagePack = EN
) -> ScopeSizeConfig:
    vocab: dict[str, Any] = {
        "delete_words": tuple(w.strip().lower() for w in language.delete_words),
        "new_words": tuple(w.strip().lower() for w in language.new_words),
        "sub_plan_header": language.sub_plan_header,
        "no_deps_word": language.no_deps_word,
    }
    defaults = ScopeSizeConfig(**vocab)
    if raw:
        _reject_unknown_keys(raw, _SCOPE_SIZE_KEYS, "scope_size")
    if not raw:
        return defaults
    limits: dict[str, int] = {}
    for key in ("max_files", "max_concerns"):
        value = raw.get(key, getattr(defaults, key))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"scope_size.{key} must be an integer >= 1 (got {value!r})")
        limits[key] = value
    return ScopeSizeConfig(
        max_files=limits["max_files"],
        max_concerns=limits["max_concerns"],
        **vocab,
    )


def _build_metrics(raw: Mapping[str, Any] | None) -> MetricsConfig:
    defaults = MetricsConfig()
    if raw:
        _reject_unknown_keys(raw, _METRICS_KEYS, "metrics")
    if not raw:
        return defaults
    if "done_step" in raw:
        done_raw = raw.get("done_step")
        done_step = (
            None
            if done_raw is None
            else (_as_str(done_raw, "metrics.done_step", expected="a step id").strip() or None)
        )
    else:
        done_step = defaults.done_step
    if "repair_templates" in raw:
        templates_raw = raw["repair_templates"]
        if not isinstance(templates_raw, list) or not all(isinstance(x, str) for x in templates_raw):
            raise ConfigError("metrics.repair_templates must be a list of strings")
        repair_templates = tuple(str(x) for x in templates_raw)
    else:
        repair_templates = defaults.repair_templates
    targets_raw = raw.get("cause_targets", {})
    if not isinstance(targets_raw, Mapping):
        raise ConfigError("metrics.cause_targets must be a mapping")
    cause_targets = {
        _reject_legacy_rule_id(
            _as_str(k, f"metrics.cause_targets.{k}", expected="a rule id"),
            field="metrics.cause_targets",
        ): _as_str(v, f"metrics.cause_targets.{k}", expected="a step id or template name")
        for k, v in targets_raw.items()
    }
    return MetricsConfig(
        done_step=done_step,
        repair_templates=repair_templates,
        cause_targets=cause_targets,
    )


def _parse_command_tuple(raw: Any, *, field: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{field} must be a non-empty list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ConfigError(f"{field} must be a non-empty list of strings")
        out.append(item)
    return tuple(out)


def _build_derived_allow(raw: Mapping[str, Any] | None) -> DerivedAllowConfig:
    if raw:
        _reject_unknown_keys(raw, _DERIVED_ALLOW_KEYS, "derived_allow")
    if not raw:
        return DerivedAllowConfig()
    if "ledger_globs" not in raw:
        return DerivedAllowConfig()
    globs_raw = raw["ledger_globs"]
    if not isinstance(globs_raw, list) or not all(isinstance(g, str) for g in globs_raw):
        raise ConfigError("derived_allow.ledger_globs must be a list of strings")
    return DerivedAllowConfig(ledger_globs=tuple(globs_raw))


def _build_main_health(raw: Any, root: Path) -> MainHealthConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError(
            "observe.main_health must be a mapping",
            hint=f"expected a mapping, got {type(raw).__name__}",
        )
    _reject_unknown_keys(raw, _MAIN_HEALTH_KEYS, "observe.main_health")
    worktree_raw = str(raw.get("worktree") or "").strip()
    if not worktree_raw:
        raise ConfigError(
            "observe.main_health.worktree is required",
            hint="set observe.main_health.worktree to a worktree path",
        )
    command_raw = raw.get("command")
    if isinstance(command_raw, str):
        command = tuple(shlex.split(command_raw))
    elif isinstance(command_raw, (list, tuple)):
        command = tuple(str(x) for x in command_raw)
    else:
        command = ()
    if not command:
        raise ConfigError(
            "observe.main_health.command is required",
            hint="set observe.main_health.command to a shell command",
        )
    halt_on_red_raw = raw.get("halt_on_red", True)
    halt_on_red = _as_bool(halt_on_red_raw, "observe.main_health.halt_on_red")
    worktree = Path(worktree_raw).expanduser()
    if not worktree.is_absolute():
        worktree = root / worktree
    timeout_seconds = _as_int(
        raw.get("timeout_seconds", 1800),
        "observe.main_health.timeout_seconds",
    )
    if timeout_seconds < 0:
        raise ConfigError(
            "observe.main_health.timeout_seconds must be >= 0",
            hint=f"got {timeout_seconds}",
        )
    return MainHealthConfig(
        worktree=worktree,
        command=command,
        base_branch=str(raw.get("base_branch") or "main"),
        timeout_seconds=timeout_seconds,
        halt_on_red=halt_on_red,
    )


def _build_observe_workflows(
    raw: Any,
    *,
    label_namespace: str,
) -> tuple[ObserveWorkflowConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("observe.workflows must be a list")
    seen: set[str] = set()
    out: list[ObserveWorkflowConfig] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"observe.workflows[{idx}] must be a mapping")
        _reject_unknown_keys(item, _OBSERVE_WORKFLOW_KEYS, f"observe.workflows[{idx}]")
        name_raw = item.get("name")
        if not isinstance(name_raw, str) or not name_raw.strip():
            raise ConfigError(f"observe.workflows[{idx}].name is required")
        name = name_raw.strip()
        if name in seen:
            raise ConfigError(f"observe.workflows: duplicate name {name!r}")
        seen.add(name)
        if name == label_namespace:
            continue
        ns_raw = item.get("label_namespace")
        if ns_raw is None or ns_raw == "":
            label_ns = name
        elif isinstance(ns_raw, str) and ns_raw.strip():
            label_ns = ns_raw.strip()
        else:
            raise ConfigError(f"observe.workflows[{idx}].label_namespace must be a string")
        out.append(ObserveWorkflowConfig(name=name, label_namespace=label_ns))
    return tuple(out)


def _build_observe(
    raw: Mapping[str, Any] | None,
    root: Path | None = None,
    *,
    label_namespace: str = "issuesmith",
) -> ObserveConfig:
    defaults = ObserveConfig()
    if raw:
        _reject_unknown_keys(raw, _OBSERVE_KEYS, "observe")
    if not raw:
        return defaults
    return ObserveConfig(
        stall_minutes=_as_int(
            raw.get("stall_minutes", defaults.stall_minutes),
            "observe.stall_minutes",
        ),
        task_timeout_minutes=_as_int(
            raw.get("task_timeout_minutes", defaults.task_timeout_minutes),
            "observe.task_timeout_minutes",
        ),
        systemic_min_issues=_as_int(
            raw.get("systemic_min_issues", defaults.systemic_min_issues),
            "observe.systemic_min_issues",
        ),
        systemic_window_minutes=_as_int(
            raw.get("systemic_window_minutes", defaults.systemic_window_minutes),
            "observe.systemic_window_minutes",
        ),
        forge_max_consecutive_errors=_as_int(
            raw.get("forge_max_consecutive_errors", defaults.forge_max_consecutive_errors),
            "observe.forge_max_consecutive_errors",
        ),
        max_api_calls=_as_int(
            raw.get("max_api_calls", defaults.max_api_calls),
            "observe.max_api_calls",
        ),
        main_health=_build_main_health(raw.get("main_health"), root or Path.cwd()),
        workflows=_build_observe_workflows(raw.get("workflows"), label_namespace=label_namespace),
    )


def _build_pin_packages(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("pin_packages must be a list of package names")
    out: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"pin_packages[{i}] must be a non-empty string")
        out.append(item)
    return tuple(out)


def _build_andon_agent_answer(raw: Any) -> AndonAgentAnswerConfig:
    defaults = AndonAgentAnswerConfig()
    if raw is None:
        return defaults
    if not isinstance(raw, Mapping):
        raise ConfigError("andon.agent_answer must be a mapping")
    _reject_unknown_keys(raw, _ANDON_AGENT_ANSWER_KEYS, "andon.agent_answer")
    if "after_issue_edit" not in raw:
        return defaults
    enabled_raw = raw["after_issue_edit"]
    if type(enabled_raw) is not bool:
        raise ConfigError("andon.agent_answer.after_issue_edit must be a bool")
    return AndonAgentAnswerConfig(after_issue_edit=enabled_raw)


def _build_andon_diagnose(raw: Any) -> AndonDiagnoseConfig:
    defaults = AndonDiagnoseConfig()
    if raw is None:
        return defaults
    if not isinstance(raw, Mapping):
        raise ConfigError("andon.diagnose must be a mapping")
    _reject_unknown_keys(raw, _ANDON_DIAGNOSE_KEYS, "andon.diagnose")
    if "enabled" in raw:
        enabled_raw = raw["enabled"]
        if type(enabled_raw) is not bool:
            raise ConfigError("andon.diagnose.enabled must be a bool")
        enabled = enabled_raw
    else:
        enabled = defaults.enabled
    step_raw = raw.get("step", defaults.step)
    if not isinstance(step_raw, str):
        raise ConfigError("andon.diagnose.step must be a non-empty string")
    step = step_raw.strip()
    if not step:
        raise ConfigError("andon.diagnose.step must be a non-empty string")
    handler_raw = raw.get("handler", defaults.handler)
    if not isinstance(handler_raw, str):
        raise ConfigError("andon.diagnose.handler must be a non-empty string")
    handler = handler_raw.strip()
    if not handler:
        raise ConfigError("andon.diagnose.handler must be a non-empty string")
    reuse_raw = raw.get("reuse_days", defaults.reuse_days)
    if isinstance(reuse_raw, bool) or not isinstance(reuse_raw, int) or reuse_raw < 1:
        raise ConfigError("andon.diagnose.reuse_days must be an integer >= 1")
    role_raw = raw.get("role", defaults.role)
    if not isinstance(role_raw, str):
        raise ConfigError("andon.diagnose.role must be a non-empty string")
    role = role_raw.strip()
    if not role:
        raise ConfigError("andon.diagnose.role must be a non-empty string")
    on_proposal: str | None
    if "on_proposal" not in raw:
        on_proposal = defaults.on_proposal
    elif raw["on_proposal"] is None:
        on_proposal = None
    else:
        hook_raw = raw["on_proposal"]
        if not isinstance(hook_raw, str):
            raise ConfigError("andon.diagnose.on_proposal must be module:function or null")
        hook = hook_raw.strip()
        if not hook:
            raise ConfigError("andon.diagnose.on_proposal must be module:function or null")
        if ":" not in hook or hook.count(":") != 1:
            raise ConfigError("andon.diagnose.on_proposal must be module:function or null")
        mod, fn = hook.split(":", 1)
        if not mod.strip() or not fn.strip():
            raise ConfigError("andon.diagnose.on_proposal must be module:function or null")
        on_proposal = hook
    return AndonDiagnoseConfig(
        enabled=enabled,
        step=step,
        handler=handler,
        reuse_days=reuse_raw,
        role=role,
        on_proposal=on_proposal,
    )


def _build_andon_on_raise(raw: Any) -> tuple[str, ...]:
    if raw is None or raw == []:
        return ()
    return _parse_command_tuple(raw, field="andon.on_raise")


def _build_andon(raw: Mapping[str, Any] | None) -> AndonConfig:
    if raw:
        _reject_unknown_keys(raw, _ANDON_KEYS, "andon")
    if not raw:
        return AndonConfig()
    agent_answer = _build_andon_agent_answer(raw.get("agent_answer"))
    diagnose = _build_andon_diagnose(raw.get("diagnose"))
    on_raise = _build_andon_on_raise(raw.get("on_raise"))
    auto_raw = raw.get("auto_answer")
    if auto_raw is None:
        return AndonConfig(diagnose=diagnose, agent_answer=agent_answer, on_raise=on_raise)
    if not isinstance(auto_raw, list):
        raise ConfigError("andon.auto_answer must be a list")
    rules: list[AutoAnswerRule] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(auto_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"andon.auto_answer[{idx}] must be a mapping")
        _reject_unknown_keys(item, _AUTO_ANSWER_RULE_KEYS, f"andon.auto_answer[{idx}]")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ConfigError(f"andon.auto_answer[{idx}].name is required")
        if name in seen_names:
            raise ConfigError(f"andon.auto_answer: duplicate name {name!r}")
        seen_names.add(name)
        match_raw = item.get("match")
        if not isinstance(match_raw, dict) or not match_raw:
            raise ConfigError(f"andon.auto_answer[{name!r}].match must be a non-empty mapping")
        match: dict[str, str] = {}
        for key, value in match_raw.items():
            key_s = str(key)
            if key_s not in _AUTO_ANSWER_MATCH_KEYS:
                raise ConfigError(
                    f"andon.auto_answer[{name!r}].match: unknown key {key_s!r}"
                )
            if key_s == "rule_id":
                match[key_s] = _reject_legacy_rule_id(
                    str(value),
                    field=f"andon.auto_answer[{name!r}].match.rule_id",
                )
            else:
                match[key_s] = str(value)
        action = str(item.get("action") or "").strip()
        if not action:
            raise ConfigError(f"andon.auto_answer[{name!r}].action is required")
        max_per_issue = _as_int(
            item.get("max_per_issue", 1),
            f"andon.auto_answer[{name!r}].max_per_issue",
        )
        if max_per_issue < 1:
            raise ConfigError(f"andon.auto_answer[{name!r}].max_per_issue must be >= 1")
        max_files = _as_int(
            item.get("max_files", 5),
            f"andon.auto_answer[{name!r}].max_files",
        )
        if max_files < 1:
            raise ConfigError(f"andon.auto_answer[{name!r}].max_files must be >= 1")
        rules.append(
            AutoAnswerRule(
                name=name,
                match=match,
                action=action,
                max_per_issue=max_per_issue,
                max_files=max_files,
            )
        )
    return AndonConfig(
        auto_answer=tuple(rules),
        diagnose=diagnose,
        agent_answer=agent_answer,
        on_raise=on_raise,
    )


def _build_api_brake(raw: Mapping[str, Any] | None) -> ApiBrakeConfig:
    defaults = ApiBrakeConfig()
    if raw:
        _reject_unknown_keys(raw, _API_BRAKE_KEYS, "api_brake")
    if not raw:
        return defaults
    return ApiBrakeConfig(
        enabled=_as_bool(raw.get("enabled", defaults.enabled), "api_brake.enabled"),
        min_remaining=_as_int(
            raw.get("min_remaining", defaults.min_remaining),
            "api_brake.min_remaining",
        ),
    )


def _build_config(data: Mapping[str, Any], *, root: Path) -> IssuesmithConfig:
    _reject_removed_env()
    _reject_legacy_vocab_keys(data)
    _reject_unknown_keys(data, _TOP_LEVEL_CONFIG_KEYS, "issuesmith.yaml")
    repo_raw = data.get("repo")
    if repo_raw is not None and repo_raw != "":
        repo_raw = _as_str(repo_raw, "repo", expected="owner/name")
    if not repo_raw or not repo_raw.strip():
        raise ConfigError(
            "issuesmith.yaml must set repo: owner/name",
            hint="set repo to owner/name",
        )
    repo = repo_raw.strip()
    ns_raw = data.get("label_namespace")
    label_namespace = (
        "issuesmith"
        if ns_raw is None or ns_raw == ""
        else _as_str(ns_raw, "label_namespace", expected="a label namespace")
    )
    timezone = str(data.get("timezone") or "UTC")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            f"timezone {timezone!r} is not a valid IANA time zone",
            hint="use an IANA name such as UTC or Asia/Tokyo",
        ) from exc
    supported_raw = data.get("supported_repos")
    if supported_raw is None:
        supported = _DEFAULT_SUPPORTED_REPOS
    elif not isinstance(supported_raw, list):
        raise ConfigError(
            "supported_repos must be a list",
            hint=(
                "expected a list of owner/name strings, "
                f"got {type(supported_raw).__name__}: {supported_raw!r}"
            ),
        )
    else:
        supported = frozenset(
            _as_str(x, f"supported_repos[{j}]", expected="owner/name")
            for j, x in enumerate(supported_raw)
        )
    paths_raw = _optional_mapping(data, "paths")
    engines_raw = _optional_mapping(data, "engines")
    concurrency_yaml = dict(_optional_mapping(data, "concurrency") or {})
    milestone_raw = _optional_mapping(data, "milestone_chain")
    steps_raw = _optional_mapping(data, "steps")
    scope_gate_raw = _optional_mapping(data, "scope_gate")
    scope_size_raw = _optional_mapping(data, "scope_size")
    metrics_raw = _optional_mapping(data, "metrics")
    derived_allow_raw = _optional_mapping(data, "derived_allow")
    observe_raw = _optional_mapping(data, "observe")
    api_brake_raw = _optional_mapping(data, "api_brake")
    andon_raw = _optional_mapping(data, "andon")
    language = _build_language(data, root=root.resolve())
    pin_packages = _build_pin_packages(data.get("pin_packages"))
    resolved_root = root.resolve()
    paths = _build_paths(paths_raw, resolved_root)
    concurrency_overlay = _load_concurrency_overlay(paths.concurrency)
    concurrency_merged = _merge_concurrency_yaml(concurrency_yaml, concurrency_overlay)
    cfg = IssuesmithConfig(
        repo=repo,
        label_namespace=label_namespace,
        timezone=timezone,
        supported_repos=supported,
        root=resolved_root,
        paths=paths,
        engines=_build_engines(engines_raw),
        concurrency=_build_concurrency(concurrency_merged or None),
        milestone_label=_build_milestone_label(data),
        milestone_chain=_build_milestone_chain(milestone_raw),
        phases=_build_phases(
            data.get("phases"),
            known_repos=supported | {repo},
        ),
        sections=dict(language.sections),
        sub_design_subsections=language.sub_design_subsections,
        steps=_build_steps(steps_raw),
        forbidden_pr_paths=_build_forbidden_pr_paths(data.get("forbidden_pr_paths")),
        forbidden_pr_paths_except=_build_forbidden_pr_paths_except(
            data.get("forbidden_pr_paths_except")
        ),
        scope_gate=_build_scope_gate(scope_gate_raw),
        scope_size=_build_scope_size(scope_size_raw, language),
        metrics=_build_metrics(metrics_raw),
        derived_allow=_build_derived_allow(derived_allow_raw),
        terminal_labels=_build_terminal_labels(data.get("terminal_labels")),
        terminal_without_merge=_build_terminal_without_merge(
            data.get("terminal_without_merge"),
        ),
        observe=_build_observe(
            observe_raw, root.resolve(), label_namespace=label_namespace
        ),
        api_brake=_build_api_brake(api_brake_raw),
        language=language,
        label_write_guard=_build_label_write_guard(data.get("label_write_guard")),
        merge_method=_build_merge_method(data.get("merge_method")),
        pin_packages=pin_packages,
        andon=_build_andon(andon_raw),
        path_env_prefixes=_build_path_env_prefixes(data.get("path_env_prefixes")),
        host_is_repo_checkout=_build_host_is_repo_checkout(
            data.get("host_is_repo_checkout")
        ),
        target_remotes=_build_target_remotes(
            data.get("target_remotes"),
            supported=supported,
            root=root.resolve(),
        ),
        line_configs=_build_line_configs(data.get("line_configs"), root=root.resolve()),
    )
    _validate_split_settings(cfg)
    _validate_phase_step_refs(cfg)
    _validate_done_step(cfg)
    return cfg


def _unknown_phase_step_hint(name: str, declared: list[str]) -> str:
    if not declared:
        return f"no steps are declared under steps; declare {name} there or fix the name"
    text = f"declare it under steps or fix the name; declared steps: {', '.join(declared)}"
    close = difflib.get_close_matches(name, declared, n=1, cutoff=0.6)
    if close:
        return f"did you mean: {close[0]}; {text}"
    return text


def _validate_phase_step_refs(cfg: IssuesmithConfig) -> None:
    declared = sorted(cfg.steps)
    for i, phase in enumerate(cfg.phases):
        for j, name in enumerate(phase.steps):
            if name in cfg.steps:
                continue
            raise ConfigError(
                f"phases[{i}].steps[{j}] references unknown step {name!r}",
                hint=_unknown_phase_step_hint(name, declared),
            )


def _validate_done_step(cfg: IssuesmithConfig) -> None:
    name = cfg.metrics.done_step
    if name is None:
        return
    known = set(cfg.steps)
    for phase in cfg.phases:
        known.update(phase.steps or (phase.entry_step,))
    if name in known:
        return
    close = difflib.get_close_matches(name, sorted(known), n=1, cutoff=0.6)
    hint = f"did you mean: {close[0]}" if close else f"known steps: {', '.join(sorted(known))}"
    raise ConfigError(
        f"metrics.done_step references unknown step {name!r}",
        hint=hint,
    )


__all__ = [
    "AndonDiagnoseConfig",
    "ApiBrakeConfig",
    "ConfigError",
    "IssuesmithConfig",
    "MainHealthConfig",
    "MilestoneChainConfig",
    "ObserveConfig",
    "PhaseConfig",
    "REPAIR_STEP_ID",
    "ReviewConfig",
    "ScopeGateConfig",
    "ScopeSizeConfig",
    "StepConfig",
    "TierConfig",
    "current_config_path",
    "get_config",
    "isolated_config_cache",
    "load_config",
]
