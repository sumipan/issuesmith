"""issuesmith instance configuration (issuesmith.yaml).

Resolves instance-specific values (repo name, paths, engines, timezone) from a
config file so the package can be reused outside this repository.
"""

from __future__ import annotations

import os
import re
import shlex
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml

from issuesmith.errors import IssuesmithError
from issuesmith.language import EN, LanguagePack, load_language_pack
from issuesmith.rule_ids import normalize_rule_id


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


def _as_bool(value: Any, key_path: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(
        f"{key_path} must be a boolean",
        hint=f"expected boolean, got {type(value).__name__}: {value!r}",
    )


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


_MERGE_YAML_KEY = "mer" + "ge"

_TOP_LEVEL_CONFIG_KEYS = frozenset({
    "andon",
    "api_brake",
    "concurrency",
    "derived_allow",
    "engines",
    "external_leak",
    "forbidden_pr_paths",
    "forbidden_pr_paths_except",
    "host_is_repo_checkout",
    "label_namespace",
    "label_write_guard",
    "language_pack",
    "lint",
    _MERGE_YAML_KEY,
    "metrics",
    "milestone_chain",
    "name",
    "observe",
    "path_env_prefixes",
    "paths",
    "phases",
    "pin_packages",
    "repo",
    "scope_coupling",
    "scope_gate",
    "scope_size",
    "steps",
    "supported_repos",
    "target_remotes",
    "terminal_labels",
    "terminal_without_merge",
    "tests",
    "timezone",
    "version",
})

_ENGINE_ROLE_KEYS = frozenset({"heavy", "light", "pause_ttl_sec", "timeout_sec"})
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
    "writes_files",
})
_STEP_CONFIG_KEYS = frozenset({
    "accepts",
    "andon_when",
    "input_kind",
    "module",
    "recheck",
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
    "auto_close_parent",
    "auto_develop",
    "child_priority",
    "enabled",
})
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
_SCOPE_COUPLING_KEYS = frozenset({"data_file_tests", "enabled", "search_dirs"})
_SCOPE_SIZE_KEYS = frozenset({
    "atomic_phrases",
    "delete_with_new",
    "enabled",
    "exclude_prefixes",
    "max_concerns",
    "max_files",
    "max_slices",
})
_ANDON_KEYS = frozenset({"auto_answer", "auto_rerun_max", "causes", "diagnose"})
_API_BRAKE_KEYS = frozenset({"enabled", "min_remaining"})
_REPAIR_KEYS = frozenset({"max", "push"})
_REVIEW_KEYS = frozenset({
    "failure_status",
    "optional_variables",
    "role",
    "success_status",
    "template",
    "tier",
})
_TIER_KEYS = frozenset({"kind", "light_max_diff_lines"})
_METRICS_KEYS = frozenset({"cause_targets", "done_step", "repair_templates"})
_MERGE_KEYS = frozenset({"rebump_max", "state_wait_attempts", "state_wait_seconds"})
_VERSION_KEYS = frozenset({"bump_command", "policy"})
_LINT_KEYS = frozenset({"command", "fix_command"})
_TESTS_KEYS = frozenset({
    "command",
    "flaky_reruns",
    "python_bin_command",
    "python_command",
    "report",
    "report_path",
})
_DERIVED_ALLOW_KEYS = frozenset({"enabled", "ledger_globs"})
_EXTERNAL_LEAK_KEYS = frozenset({"cjk_allowed_targets", "cjk_free_external_targets"})

_CONFIG_ENV = "ISSUESMITH_CONFIG"
_CONFIG_FILENAME = "issuesmith.yaml"


def _warn_normalized_rule_id(*, field: str, before: str, after: str) -> None:
    if before == after:
        return
    warnings.warn(
        f"{field}: legacy rule id {before!r} is deprecated; use {after!r}",
        DeprecationWarning,
        stacklevel=5,
    )


def _normalize_config_rule_id(value: str, *, field: str) -> str:
    after = normalize_rule_id(value)
    _warn_normalized_rule_id(field=field, before=value, after=after)
    return after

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
    "diagnoses": "jobs/issuesmith-diagnoses.jsonl",
    "quota_state": "jobs/quota-gate.json",
    "metrics": "jobs/metrics.jsonl",
    "worktrees_dir": ".claude/worktrees",
    "external_dir": ".claude/external",
    "workflow": "workflows/issuesmith.yml",
    "template_dir": "workflows/issuesmith",
    "engine_state": ".pipeline-state/issuesmith-engine.yml",
}

_PATHS_CONFIG_KEYS = frozenset(_DEFAULT_REL_PATHS) | frozenset({
    "brake_state",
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
    diagnoses: Path = field(default_factory=lambda: Path("jobs/issuesmith-diagnoses.jsonl"))
    lanes: Path | None = None
    concurrency: Path | None = None


_AUTO_ANSWER_MATCH_KEYS = frozenset({"step", "kind", "rule_id"})


@dataclass(frozen=True)
class AutoAnswerRule:
    name: str
    match: Mapping[str, str]
    action: str
    max_per_issue: int = 1


@dataclass(frozen=True)
class AndonDiagnoseConfig:
    enabled: bool = False
    step: str = "diagnose"
    handler: str = "diagnose"
    reuse_days: int = 7
    role: str = "design"
    on_proposal: str | None = None


@dataclass(frozen=True)
class AndonConfig:
    auto_answer: tuple[AutoAnswerRule, ...] = ()
    causes: Mapping[str, str] = field(default_factory=dict)
    auto_rerun_max: int = 1
    diagnose: AndonDiagnoseConfig = field(default_factory=AndonDiagnoseConfig)


@dataclass(frozen=True)
class RoleConfig:
    heavy: tuple[tuple[str, str], ...]
    timeout_sec: float
    light: tuple[tuple[str, str], ...] | None = None
    # Rate-limit pause lifetime; resume_at = observed_at + pause_ttl_sec (#4987).
    pause_ttl_sec: int = 3600


@dataclass(frozen=True)
class ConcurrencyConfig:
    default: int
    per_engine: Mapping[str, int]
    strict_order: bool = False
    # Requests started per dispatch tick (across engines). 1 keeps the historical one-per-tick pace.
    max_dispatch_per_tick: int = 1

    def limit(self, engine: str) -> int:
        return self.per_engine.get(engine, self.default)


@dataclass(frozen=True)
class MilestoneChainConfig:
    enabled: bool = False
    child_priority: str = "normal"
    auto_develop: bool = True
    auto_close_parent: bool = True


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
    tier: str | None = None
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
    redo_on_conflict: str | None = None
    repair: RepairConfig = field(default_factory=RepairConfig)
    review: ReviewConfig | None = None
    tier: TierConfig | None = None
    verify: Literal["design_doc"] | None = None


_DEFAULT_STEPS: dict[str, StepConfig] = {}

# PR diff scope gate defaults (#3178). Mirrored in issuesmith.yaml.
_DEFAULT_FORBIDDEN_PR_PATHS: tuple[str, ...] = (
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
class ScopeCouplingConfig:
    """CP1/B1 scope coupling gate.

    ``enabled: false`` turns the gate off entirely (it can contradict scope_breadth
    on core-module changes, so hosts may keep it off until it is redesigned).
    ``data_file_tests`` makes the file name of a modified data / config file a required key
    so tests pinning its contents join allow_paths.
    """

    enabled: bool = True
    search_dirs: tuple[str, ...] = ("tests", "src")
    data_file_tests: bool = True


@dataclass(frozen=True)
class ScopeSizeConfig:
    """B1 Issue size gate: limits read from the Issue's change table."""

    enabled: bool = True
    max_files: int = 8
    max_concerns: int = 4
    max_slices: int = 3
    delete_with_new: bool = False
    exclude_prefixes: tuple[str, ...] = (
        "tests/", "docs/", "README.md", "CHANGELOG.md", "pyproject.toml",
    )
    # Vocabulary of the host's Issue bodies, derived from the language pack
    # (``Config.language``). Kind words are matched case-insensitively.
    delete_words: tuple[str, ...] = EN.delete_words
    new_words: tuple[str, ...] = EN.new_words
    sub_plan_header: str = EN.sub_plan_header
    no_deps_word: str = EN.no_deps_word
    atomic_phrases: tuple[str, ...] = ()


@dataclass(frozen=True)
class MetricsConfig:
    """Rework metrics options (``issuesmith.yaml`` ``metrics:`` section, #4431)."""

    done_step: str | None = None
    repair_templates: tuple[str, ...] = ()
    cause_targets: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MergeConfig:
    """Develop merge step timing and rebump limits (``issuesmith.yaml`` ``merge:`` section)."""

    state_wait_attempts: int = 5
    state_wait_seconds: float = 3.0
    rebump_max: int = 3


@dataclass(frozen=True)
class VersionConfig:
    """Publish version-bump policy (``issuesmith.yaml`` ``version:`` section, #7789)."""

    policy: Literal["auto", "none", "pyproject", "command"] = "auto"
    bump_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class LintConfig:
    """Lint gate options (``issuesmith.yaml`` ``lint:`` section)."""

    command: tuple[str, ...] = ()
    fix_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestsConfig:
    """Pytest gate options (``issuesmith.yaml`` ``tests:`` section)."""

    flaky_reruns: int = 2
    python_command: tuple[str, ...] = ("python",)
    python_bin_command: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    report: str = ""
    report_path: str = ""


@dataclass(frozen=True)
class DerivedAllowConfig:
    """Derived allow_paths for newly failing tests in the requires loop (#3756).

    ``enabled: false`` restores the strict allow_paths-only behaviour.
    ``ledger_globs``: ratchet ledgers next to a newly failing test that repair may
    shrink (#4791). An empty tuple disables ledger derivation.
    """

    enabled: bool = True
    ledger_globs: tuple[str, ...] = ("tests/conventions/known_*.txt",)


@dataclass(frozen=True)
class ExternalLeakConfig:
    """Options of the ``external_leak`` worktree gate.

    ``cjk_free_external_targets``: when true, added lines of a branch whose Issue
    targets another repository (``target_repo`` differs from ``repo``) must not
    contain CJK characters (literal or ``\\uXXXX`` escaped). Hosts that keep their
    public repositories English-only enable this so P1's repair loop fixes the lines
    instead of a later publish check stopping the pipeline.

    ``cjk_allowed_targets``: ``owner/repo`` names whose external branches skip the
    CJK added-line check while ``cjk_free_external_targets`` is enabled (default: none).
    """

    cjk_free_external_targets: bool = False
    cjk_allowed_targets: tuple[str, ...] = ()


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
class ApiBreakConfig:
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
    milestone_chain: MilestoneChainConfig = field(default_factory=MilestoneChainConfig)
    phases: tuple[PhaseConfig, ...] = ()
    sections: Mapping[str, str] = field(default_factory=lambda: dict(EN.sections))
    sub_design_subsections: tuple[str, ...] = EN.sub_design_subsections
    steps: Mapping[str, StepConfig] = field(default_factory=lambda: dict(_DEFAULT_STEPS))
    forbidden_pr_paths: tuple[str, ...] = _DEFAULT_FORBIDDEN_PR_PATHS
    forbidden_pr_paths_except: tuple[str, ...] = ()
    scope_gate: ScopeGateConfig = field(default_factory=ScopeGateConfig)
    scope_coupling: ScopeCouplingConfig = field(default_factory=ScopeCouplingConfig)
    scope_size: ScopeSizeConfig = field(default_factory=ScopeSizeConfig)
    tests: TestsConfig = field(default_factory=TestsConfig)
    lint: LintConfig = field(default_factory=LintConfig)
    version: VersionConfig = field(default_factory=VersionConfig)
    merge: MergeConfig = field(default_factory=MergeConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    derived_allow: DerivedAllowConfig = field(default_factory=DerivedAllowConfig)
    external_leak: ExternalLeakConfig = field(default_factory=ExternalLeakConfig)
    terminal_labels: tuple[str, ...] = ()
    terminal_without_merge: tuple[str, ...] = ()
    observe: ObserveConfig = field(default_factory=ObserveConfig)
    api_brake: ApiBreakConfig = field(default_factory=ApiBreakConfig)
    language: LanguagePack = EN
    label_write_guard: Literal["warn", "enforce"] = "warn"
    pin_packages: tuple[str, ...] = ()
    andon: AndonConfig = field(default_factory=AndonConfig)
    path_env_prefixes: tuple[str, ...] = ()
    host_is_repo_checkout: bool = True
    target_remotes: Mapping[str, str] = field(default_factory=dict)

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
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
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


_cached: IssuesmithConfig | None = None


def reset_config_cache() -> None:
    """Clear the get_config() cache (for tests)."""
    global _cached
    _cached = None


def get_config() -> IssuesmithConfig:
    """Return cached IssuesmithConfig (loads once per process unless reset)."""
    global _cached
    if _cached is None:
        _cached = load_config()
    return _cached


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
        root = _PACKAGE_FILE.parents[2]
        return _build_config({}, root=root)
    data = _read_yaml(resolved)
    return _build_config(data, root=resolved.parent.resolve())


def _resolve_config_path(path: Path | None) -> Path | None:
    if path is not None:
        p = Path(path)
        return p if p.is_file() else None

    env = os.environ.get(_CONFIG_ENV, "").strip()
    if env:
        p = Path(env)
        return p if p.is_file() else None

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
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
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
    p = Path(value)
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
                src[key] = str(raw[key])
    resolved = {k: _abs(root, v) for k, v in src.items()}
    if raw and raw.get("brake_state") is not None:
        raise ConfigError(
            "paths.brake_state is no longer supported; use paths.quota_state"
        )
    lanes: Path | None = None
    if raw and raw.get("lanes") is not None:
        lanes = _abs(root, str(raw["lanes"]))
    concurrency: Path | None = None
    if raw and raw.get("concurrency") is not None:
        concurrency = _abs(root, str(raw["concurrency"]))
    return PathsConfig(**resolved, lanes=lanes, concurrency=concurrency)


_CONCURRENCY_OVERLAY_KEYS = frozenset({
    "default", "per_engine", "strict_order", "max_dispatch_per_tick",
})


def _load_concurrency_overlay(path: Path | None) -> dict[str, Any]:
    """Read and validate ``paths.concurrency``; return only keys present in the file."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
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
        elif key == "strict_order":
            if not isinstance(val, bool):
                raise ConfigError(
                    f"paths.concurrency {path}: strict_order must be a boolean"
                )
            out["strict_order"] = val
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
    for key in ("default", "strict_order", "max_dispatch_per_tick"):
        if key in overlay:
            merged[key] = overlay[key]
    return merged


def _build_pause_ttl_sec(raw: Any, role: str) -> int:
    if raw is None:
        return 3600
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ConfigError(
            f"engines.{role}.pause_ttl_sec must be a positive integer",
            hint=f"expected a positive integer, got {type(raw).__name__}: {raw!r}",
        )
    return raw


_LEGACY_ENGINE_KEYS = ("allowed", "default_model", "light_model")
_ROUTE_EXAMPLE = "heavy: [[claude, <model>], ...]"


def _parse_route_pairs(raw: Any, role: str, key: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ConfigError(f"engines.{role}.{key} must be a non-empty list of [engine, model] pairs")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ConfigError(
                f"engines.{role}.{key} entries must be [engine, model] pairs with two non-empty strings"
            )
        engine = str(item[0]).strip()
        model = str(item[1]).strip()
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
    timeout = float(raw.get("timeout_sec") or 0)
    return RoleConfig(
        heavy=heavy,
        light=light,
        timeout_sec=timeout,
        pause_ttl_sec=_build_pause_ttl_sec(raw.get("pause_ttl_sec"), role),
    )


def _build_engines(raw: Mapping[str, Any] | None) -> dict[str, RoleConfig]:
    base = {k: dict(v) for k, v in _DEFAULT_ENGINES.items()}
    if raw:
        for role, conf in raw.items():
            if not isinstance(conf, dict):
                continue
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
    per_raw = raw.get("per_engine") or {}
    per_engine = {
        str(k): _as_int(v, f"concurrency.per_engine.{k}")
        for k, v in dict(per_raw).items()
    }
    strict_order = _as_bool(raw.get("strict_order", False), "concurrency.strict_order")
    mdpt_raw = raw.get("max_dispatch_per_tick")
    mdpt = 1 if mdpt_raw is None else _as_int(mdpt_raw, "concurrency.max_dispatch_per_tick")
    max_dispatch_per_tick = max(1, mdpt)
    return ConcurrencyConfig(
        default=default,
        per_engine=per_engine,
        strict_order=strict_order,
        max_dispatch_per_tick=max_dispatch_per_tick,
    )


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
    return MilestoneChainConfig(
        enabled=_as_bool(raw.get("enabled", False), "milestone_chain.enabled"),
        child_priority=child_priority,
        auto_develop=_as_bool(raw.get("auto_develop", True), "milestone_chain.auto_develop"),
        auto_close_parent=_as_bool(
            raw.get("auto_close_parent", True),
            "milestone_chain.auto_close_parent",
        ),
    )


def _label_list(raw: Any, *, field: str, index: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            f"phases[{index}].{field} must be a list of strings",
            hint="expected a list of strings",
        )
    return tuple(str(x) for x in raw if x)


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
        handler = str(item.get("handler") or "").strip()
        if not handler:
            raise ConfigError(f"phases[{i}].handler is required")
        preconditions = _label_list(item.get("preconditions"), field="preconditions", index=i)
        excludes = _label_list(item.get("excludes"), field="excludes", index=i)
        repos_raw = item.get("repos")
        if repos_raw is None:
            repos: tuple[str, ...] = ()
        elif isinstance(repos_raw, list):
            repos = tuple(str(x) for x in repos_raw if x)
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
            steps = tuple(str(x) for x in raw_steps if x)
        else:
            raise ConfigError(
                f"phases[{i}].steps must be a list of step ids",
                hint="expected a list of step ids",
            )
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
            )
        )
    if not phases:
        raise ConfigError(
            "phases must not be empty",
            hint="declare at least one phase",
        )
    owner: dict[str, str] = {}
    for phase in phases:
        for step in phase.steps or (phase.entry_step,):
            if step in owner and owner[step] != phase.name:
                raise ConfigError(
                    f"step {step!r} is declared by phases {owner[step]!r} and {phase.name!r}"
                )
            owner[step] = phase.name
    return tuple(phases)


def _build_label_write_guard(raw: Any) -> Literal["warn", "enforce"]:
    if raw is None:
        return "warn"
    if raw == "warn" or raw == "enforce":
        return raw
    raise ConfigError(f"label_write_guard must be 'warn' or 'enforce', got {raw!r}")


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
    tier_raw = raw.get("tier")
    tier = None if tier_raw is None else str(tier_raw)
    optional_raw = raw.get("optional_variables", [])
    if not isinstance(optional_raw, list) or any(
        not isinstance(v, str) or not v.strip() for v in optional_raw
    ):
        raise ConfigError(
            f"steps.{step_id}.review.optional_variables must be a list of non-empty strings"
        )
    return ReviewConfig(
        role=str(raw["role"]),
        template=str(raw["template"]),
        success_status=str(raw["success_status"]),
        failure_status=str(raw["failure_status"]),
        tier=tier,
        optional_variables=tuple(optional_raw),
    )


def _build_tier(raw: Any, step_id: str) -> TierConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError(f"steps.{step_id}.tier must be a mapping")
    _reject_unknown_keys(raw, _TIER_KEYS, f"steps.{step_id}.tier")
    kind_raw = raw.get("kind")
    kind = str(kind_raw) if kind_raw is not None else ""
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


def _build_step_verify(raw: Any, step_id: str) -> Literal["design_doc"] | None:
    if raw is None:
        return None
    verify = str(raw)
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
        module = str(module_raw).strip() if module_raw else ""
        template_raw = conf.get("template")
        template = None if template_raw is None else str(template_raw)

        # requires / input_kind are optional (backward compat). Only the shape is checked here:
        # gate ids and gate/step input_kind compatibility are validated by
        # ``issuesmith.gates.validate_step_requires`` (doctor / dispatch / config show).
        # Loading the config must not import the gate registry: the registry pulls in every
        # gate rule, some of which call ``get_config()`` at import time, which re-enters this
        # loader while ``issuesmith.gates`` is half-initialised.
        requires: tuple[str, ...] = ()
        requires_declared: bool = False
        input_kind: str = "issue"
        if "requires" in conf:
            requires_raw = conf["requires"]
            if not isinstance(requires_raw, list):
                raise ConfigError(f"steps.{step_id}.requires must be a list")
            requires = tuple(str(g) for g in requires_raw)
            requires_declared = True
        if "input_kind" in conf:
            input_kind = str(conf["input_kind"])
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
            recheck = tuple(str(g) for g in recheck_raw)
        accepts: tuple[str, ...] = ()
        if "accepts" in conf:
            accepts_raw = conf["accepts"]
            if not isinstance(accepts_raw, list):
                raise ConfigError(f"steps.{step_id}.accepts must be a list")
            accepts = tuple(str(x) for x in accepts_raw)
        andon_when: tuple[str, ...] = ()
        if "andon_when" in conf:
            andon_raw = conf["andon_when"]
            if not isinstance(andon_raw, list):
                raise ConfigError(f"steps.{step_id}.andon_when must be a list")
            andon_when = tuple(
                _normalize_config_rule_id(str(x), field=f"steps.{step_id}.andon_when")
                for x in andon_raw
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

        steps[str(step_id)] = StepConfig(
            module=module,
            template=template,
            requires=requires,
            input_kind=input_kind,  # type: ignore[arg-type]
            requires_declared=requires_declared,
            recheck=recheck,
            accepts=accepts,
            andon_when=andon_when,
            redo_on_conflict=redo_on_conflict,
            repair=repair,
            review=review,
            tier=tier,
            verify=verify,
        )
    _validate_redo_on_conflict_refs(steps)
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


def _build_forbidden_pr_paths(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return _DEFAULT_FORBIDDEN_PR_PATHS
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
    return tuple(str(x) for x in raw)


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


def _build_scope_coupling(raw: Mapping[str, Any] | None) -> ScopeCouplingConfig:
    if not raw:
        return ScopeCouplingConfig()
    if "ignore_symbols" in raw:
        raise ConfigError(
            "scope_coupling.ignore_symbols is no longer supported; "
            "remove it from issuesmith.yaml (requires-chain validation replaced it)"
        )
    _reject_unknown_keys(raw, _SCOPE_COUPLING_KEYS, "scope_coupling")
    enabled_raw = raw.get("enabled")
    enabled = (
        True
        if enabled_raw is None
        else _as_bool(enabled_raw, "scope_coupling.enabled")
    )
    dft_raw = raw.get("data_file_tests")
    data_file_tests = (
        True
        if dft_raw is None
        else _as_bool(dft_raw, "scope_coupling.data_file_tests")
    )
    search_dirs: tuple[str, ...] = ("tests", "src")
    if "search_dirs" in raw:
        sd_raw = raw["search_dirs"]
        if not isinstance(sd_raw, list) or not sd_raw:
            raise ConfigError(
                "scope_coupling.search_dirs must be a non-empty list of directory names"
            )
        stripped = [str(x).strip() for x in sd_raw]
        if any(not s for s in stripped):
            raise ConfigError(
                "scope_coupling.search_dirs must be a non-empty list of directory names"
            )
        seen: dict[str, None] = {}
        for s in stripped:
            seen[s] = None
        search_dirs = tuple(seen.keys())
    return ScopeCouplingConfig(
        enabled=enabled, search_dirs=search_dirs, data_file_tests=data_file_tests
    )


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
    for key in ("max_files", "max_concerns", "max_slices"):
        value = raw.get(key, getattr(defaults, key))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"scope_size.{key} must be an integer >= 1 (got {value!r})")
        limits[key] = value
    exclude_prefixes = defaults.exclude_prefixes
    if "exclude_prefixes" in raw:
        ex_raw = raw["exclude_prefixes"]
        if not isinstance(ex_raw, list) or not all(isinstance(x, str) for x in ex_raw):
            raise ConfigError("scope_size.exclude_prefixes must be a list of strings")
        exclude_prefixes = tuple(ex_raw)
    atomic_phrases = defaults.atomic_phrases
    if "atomic_phrases" in raw:
        ap_raw = raw["atomic_phrases"]
        if not isinstance(ap_raw, list):
            raise ConfigError(
                "scope_size.atomic_phrases must be a list of non-empty strings"
            )
        validated: list[str] = []
        for item in ap_raw:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(
                    "scope_size.atomic_phrases must be a list of non-empty strings"
                )
            validated.append(item)
        atomic_phrases = tuple(validated)
    return ScopeSizeConfig(
        enabled=_as_bool(raw.get("enabled", defaults.enabled), "scope_size.enabled"),
        max_files=limits["max_files"],
        max_concerns=limits["max_concerns"],
        max_slices=limits["max_slices"],
        delete_with_new=_as_bool(
            raw.get("delete_with_new", defaults.delete_with_new),
            "scope_size.delete_with_new",
        ),
        exclude_prefixes=exclude_prefixes,
        atomic_phrases=atomic_phrases,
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
        done_step = None if done_raw is None else (str(done_raw).strip() or None)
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
        _normalize_config_rule_id(str(k), field="metrics.cause_targets"): str(v)
        for k, v in targets_raw.items()
    }
    return MetricsConfig(
        done_step=done_step,
        repair_templates=repair_templates,
        cause_targets=cause_targets,
    )


def _parse_tests_python_command(raw: Any, root: Path) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("tests.python_command must be a non-empty list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ConfigError("tests.python_command must be a non-empty list of strings")
        out.append(item)
    head = out[0]
    if "/" in head and not Path(head).is_absolute():
        out[0] = str(_abs(root, head))
    return tuple(out)


def _parse_tests_python_bin_command(raw: Any, root: Path) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("tests.python_bin_command must be a non-empty list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ConfigError("tests.python_bin_command must be a non-empty list of strings")
        out.append(item)
    head = out[0]
    if "/" in head and not Path(head).is_absolute():
        out[0] = str(_abs(root, head))
    return tuple(out)


def _parse_command_tuple(raw: Any, *, field: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{field} must be a non-empty list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ConfigError(f"{field} must be a non-empty list of strings")
        out.append(item)
    return tuple(out)


_VERSION_POLICIES = frozenset({"auto", "none", "pyproject", "command"})


def _build_merge(raw: Mapping[str, Any] | None) -> MergeConfig:
    defaults = MergeConfig()
    if raw:
        _reject_unknown_keys(raw, _MERGE_KEYS, _MERGE_YAML_KEY)
    if not raw:
        return defaults
    attempts = defaults.state_wait_attempts
    if "state_wait_attempts" in raw:
        val = raw["state_wait_attempts"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ConfigError(
                f"merge.state_wait_attempts must be an integer >= 1 (got {val!r})"
            )
        attempts = val
    wait_sec = defaults.state_wait_seconds
    if "state_wait_seconds" in raw:
        val = raw["state_wait_seconds"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise ConfigError(
                f"merge.state_wait_seconds must be a number >= 0 (got {val!r})"
            )
        wait_sec = float(val)
    rebump_max = defaults.rebump_max
    if "rebump_max" in raw:
        val = raw["rebump_max"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ConfigError(
                f"merge.rebump_max must be a non-negative integer (got {val!r})"
            )
        rebump_max = val
    return MergeConfig(
        state_wait_attempts=attempts,
        state_wait_seconds=wait_sec,
        rebump_max=rebump_max,
    )


def _build_version(raw: Mapping[str, Any] | None) -> VersionConfig:
    defaults = VersionConfig()
    if raw:
        _reject_unknown_keys(raw, _VERSION_KEYS, "version")
    if not raw:
        return defaults
    policy_raw = raw.get("policy", defaults.policy)
    policy = str(policy_raw)
    if policy not in _VERSION_POLICIES:
        raise ConfigError(
            f"version.policy must be one of {sorted(_VERSION_POLICIES)}, got {policy!r}"
        )
    bump_command = defaults.bump_command
    if "bump_command" in raw:
        bump_command = _parse_command_tuple(
            raw["bump_command"], field="version.bump_command"
        )
    if policy == "command" and not bump_command:
        raise ConfigError(
            "version.bump_command is required when version.policy is 'command'"
        )
    policy_lit: Literal["auto", "none", "pyproject", "command"] = policy  # type: ignore[assignment]
    return VersionConfig(policy=policy_lit, bump_command=bump_command)


def _build_lint(raw: Mapping[str, Any] | None) -> LintConfig:
    defaults = LintConfig()
    if raw:
        _reject_unknown_keys(raw, _LINT_KEYS, "lint")
    if not raw:
        return defaults
    command = defaults.command
    if "command" in raw:
        command = _parse_command_tuple(raw["command"], field="lint.command")
    fix_command = defaults.fix_command
    if "fix_command" in raw:
        fix_command = _parse_command_tuple(raw["fix_command"], field="lint.fix_command")
    if fix_command and not command:
        raise ConfigError("lint.fix_command requires lint.command")
    return LintConfig(command=command, fix_command=fix_command)


def _build_tests(raw: Mapping[str, Any] | None, root: Path) -> TestsConfig:
    defaults = TestsConfig()
    if raw:
        _reject_unknown_keys(raw, _TESTS_KEYS, "tests")
    if not raw:
        return defaults
    if "python_command" in raw and "python_bin_command" in raw:
        raise ConfigError(
            "tests.python_command and tests.python_bin_command are mutually exclusive"
        )
    reruns_raw = raw.get("flaky_reruns", defaults.flaky_reruns)
    if isinstance(reruns_raw, bool) or not isinstance(reruns_raw, int) or reruns_raw < 0:
        raise ConfigError("tests.flaky_reruns must be an integer >= 0")
    python_command = defaults.python_command
    if "python_command" in raw:
        python_command = _parse_tests_python_command(raw["python_command"], root)
    python_bin_command = defaults.python_bin_command
    if "python_bin_command" in raw:
        python_bin_command = _parse_tests_python_bin_command(raw["python_bin_command"], root)
    command = defaults.command
    if "command" in raw:
        command = _parse_command_tuple(raw["command"], field="tests.command")
    report = defaults.report
    if "report" in raw:
        if not isinstance(raw["report"], str) or not str(raw["report"]).strip():
            raise ConfigError("tests.report must be a non-empty string")
        report = str(raw["report"]).strip()
    report_path = defaults.report_path
    if "report_path" in raw:
        if not isinstance(raw["report_path"], str) or not str(raw["report_path"]).strip():
            raise ConfigError("tests.report_path must be a non-empty string")
        report_path = str(raw["report_path"]).strip()
    if report and report != "junit":
        raise ConfigError("tests.report must be 'junit'")
    if bool(report) != bool(report_path):
        raise ConfigError("tests.report and tests.report_path must be set together")
    if report and not command:
        raise ConfigError("tests.report requires tests.command")
    if report_path and Path(report_path).is_absolute():
        raise ConfigError("tests.report_path must be a relative path")
    if report_path and (".." in Path(report_path).parts):
        raise ConfigError("tests.report_path must not contain '..'")
    return TestsConfig(
        flaky_reruns=reruns_raw,
        python_command=python_command,
        python_bin_command=python_bin_command,
        command=command,
        report=report,
        report_path=report_path,
    )


def _build_derived_allow(raw: Mapping[str, Any] | None) -> DerivedAllowConfig:
    if raw:
        _reject_unknown_keys(raw, _DERIVED_ALLOW_KEYS, "derived_allow")
    if not raw:
        return DerivedAllowConfig()
    enabled_raw = raw.get("enabled")
    enabled = (
        True
        if enabled_raw is None
        else _as_bool(enabled_raw, "derived_allow.enabled")
    )
    if "ledger_globs" not in raw:
        return DerivedAllowConfig(enabled=enabled)
    globs_raw = raw["ledger_globs"]
    if not isinstance(globs_raw, list) or not all(isinstance(g, str) for g in globs_raw):
        raise ConfigError("derived_allow.ledger_globs must be a list of strings")
    return DerivedAllowConfig(enabled=enabled, ledger_globs=tuple(globs_raw))


def _build_cjk_allowed_targets(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(
            "external_leak.cjk_allowed_targets must be a list of strings",
            hint="expected a list of non-empty owner/repo strings",
        )
    return tuple(str(item).strip() for item in raw)


def _build_external_leak(raw: Mapping[str, Any] | None) -> ExternalLeakConfig:
    if raw:
        _reject_unknown_keys(raw, _EXTERNAL_LEAK_KEYS, "external_leak")
    if not raw:
        return ExternalLeakConfig()
    target_raw = raw.get("cjk_free_external_targets", False)
    return ExternalLeakConfig(
        cjk_free_external_targets=_as_bool(
            target_raw, "external_leak.cjk_free_external_targets"
        ),
        cjk_allowed_targets=_build_cjk_allowed_targets(raw.get("cjk_allowed_targets")),
    )


def _build_main_health(raw: Any, root: Path) -> MainHealthConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError(
            "observe.main_health must be a mapping",
            hint=f"expected a mapping, got {type(raw).__name__}",
        )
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
    return MainHealthConfig(
        worktree=worktree,
        command=command,
        base_branch=str(raw.get("base_branch") or "main"),
        timeout_seconds=_as_int(
            raw.get("timeout_seconds", 1800),
            "observe.main_health.timeout_seconds",
        ),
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


_VALID_ANDON_CAUSES = frozenset(
    {
        "transient",
        "contention",
        "environment",
        "issue_design",
        "line_defect",
        "review_failed",
        "unknown",
    }
)


def _build_andon_causes(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError("andon.causes must be a mapping")
    out: dict[str, str] = {}
    for key, value in raw.items():
        prefix = str(key)
        if not prefix:
            raise ConfigError("andon.causes keys must be non-empty strings")
        cause = str(value)
        if cause not in _VALID_ANDON_CAUSES:
            raise ConfigError(f"andon.causes[{prefix!r}] must be one of {_VALID_ANDON_CAUSES}")
        out[prefix] = cause
    return out


def _build_andon_diagnose(raw: Any) -> AndonDiagnoseConfig:
    defaults = AndonDiagnoseConfig()
    if raw is None:
        return defaults
    if not isinstance(raw, Mapping):
        raise ConfigError("andon.diagnose must be a mapping")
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


def _build_andon_auto_rerun_max(raw: Any) -> int:
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError("andon.auto_rerun_max must be a non-negative integer")
    if raw < 0:
        raise ConfigError("andon.auto_rerun_max must be a non-negative integer")
    return raw


def _build_andon(raw: Mapping[str, Any] | None) -> AndonConfig:
    if raw:
        _reject_unknown_keys(raw, _ANDON_KEYS, "andon")
    if not raw:
        return AndonConfig()
    causes = _build_andon_causes(raw.get("causes"))
    auto_rerun_max = _build_andon_auto_rerun_max(raw.get("auto_rerun_max"))
    diagnose = _build_andon_diagnose(raw.get("diagnose"))
    auto_raw = raw.get("auto_answer")
    if auto_raw is None:
        return AndonConfig(causes=causes, auto_rerun_max=auto_rerun_max, diagnose=diagnose)
    if not isinstance(auto_raw, list):
        raise ConfigError("andon.auto_answer must be a list")
    rules: list[AutoAnswerRule] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(auto_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"andon.auto_answer[{idx}] must be a mapping")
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
                match[key_s] = _normalize_config_rule_id(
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
        rules.append(
            AutoAnswerRule(
                name=name,
                match=match,
                action=action,
                max_per_issue=max_per_issue,
            )
        )
    return AndonConfig(
        auto_answer=tuple(rules),
        causes=causes,
        auto_rerun_max=auto_rerun_max,
        diagnose=diagnose,
    )


def _build_api_brake(raw: Mapping[str, Any] | None) -> ApiBreakConfig:
    defaults = ApiBreakConfig()
    if raw:
        _reject_unknown_keys(raw, _API_BRAKE_KEYS, "api_brake")
    if not raw:
        return defaults
    return ApiBreakConfig(
        enabled=_as_bool(raw.get("enabled", defaults.enabled), "api_brake.enabled"),
        min_remaining=_as_int(
            raw.get("min_remaining", defaults.min_remaining),
            "api_brake.min_remaining",
        ),
    )


def _build_config(data: Mapping[str, Any], *, root: Path) -> IssuesmithConfig:
    _reject_legacy_vocab_keys(data)
    _reject_unknown_keys(data, _TOP_LEVEL_CONFIG_KEYS, "issuesmith.yaml")
    repo_raw = data.get("repo")
    if not repo_raw or not str(repo_raw).strip():
        raise ConfigError(
            "issuesmith.yaml must set repo: owner/name",
            hint="set repo to owner/name",
        )
    repo = str(repo_raw).strip()
    label_namespace = str(data.get("label_namespace") or "issuesmith")
    timezone = str(data.get("timezone") or "Asia/Tokyo")
    supported_raw = data.get("supported_repos")
    if supported_raw is None:
        supported = _DEFAULT_SUPPORTED_REPOS
    else:
        supported = frozenset(str(x) for x in supported_raw)
    paths_raw = data.get("paths") if isinstance(data.get("paths"), dict) else None
    engines_raw = data.get("engines") if isinstance(data.get("engines"), dict) else None
    concurrency_yaml = (
        dict(data["concurrency"])
        if isinstance(data.get("concurrency"), dict)
        else {}
    )
    milestone_raw = data.get("milestone_chain") if isinstance(data.get("milestone_chain"), dict) else None
    steps_raw = data.get("steps") if isinstance(data.get("steps"), dict) else None
    scope_gate_raw = (
        data.get("scope_gate") if isinstance(data.get("scope_gate"), dict) else None
    )
    scope_coupling_raw = (
        data.get("scope_coupling") if isinstance(data.get("scope_coupling"), dict) else None
    )
    scope_size_raw = (
        data.get("scope_size") if isinstance(data.get("scope_size"), dict) else None
    )
    tests_raw = data.get("tests") if isinstance(data.get("tests"), dict) else None
    lint_raw = data.get("lint") if isinstance(data.get("lint"), dict) else None
    version_raw = data.get("version") if isinstance(data.get("version"), dict) else None
    merge_raw = (
        data.get(_MERGE_YAML_KEY)
        if isinstance(data.get(_MERGE_YAML_KEY), dict)
        else None
    )
    metrics_raw = data.get("metrics") if isinstance(data.get("metrics"), dict) else None
    derived_allow_raw = (
        data.get("derived_allow") if isinstance(data.get("derived_allow"), dict) else None
    )
    external_leak_raw = (
        data.get("external_leak") if isinstance(data.get("external_leak"), dict) else None
    )
    observe_raw = data.get("observe") if isinstance(data.get("observe"), dict) else None
    api_brake_raw = (
        data.get("api_brake") if isinstance(data.get("api_brake"), dict) else None
    )
    andon_raw = data.get("andon") if isinstance(data.get("andon"), dict) else None
    language = _build_language(data, root=root.resolve())
    pin_packages = _build_pin_packages(data.get("pin_packages"))
    resolved_root = root.resolve()
    paths = _build_paths(paths_raw, resolved_root)
    concurrency_overlay = _load_concurrency_overlay(paths.concurrency)
    concurrency_merged = _merge_concurrency_yaml(concurrency_yaml, concurrency_overlay)
    return IssuesmithConfig(
        repo=repo,
        label_namespace=label_namespace,
        timezone=timezone,
        supported_repos=supported,
        root=resolved_root,
        paths=paths,
        engines=_build_engines(engines_raw),
        concurrency=_build_concurrency(concurrency_merged or None),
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
        scope_coupling=_build_scope_coupling(scope_coupling_raw),
        scope_size=_build_scope_size(scope_size_raw, language),
        tests=_build_tests(tests_raw, root.resolve()),
        lint=_build_lint(lint_raw),
        version=_build_version(version_raw),
        merge=_build_merge(merge_raw),
        metrics=_build_metrics(metrics_raw),
        derived_allow=_build_derived_allow(derived_allow_raw),
        external_leak=_build_external_leak(external_leak_raw),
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
    )


__all__ = ["get_config", "load_config", "IssuesmithConfig", "LanguagePack"]
