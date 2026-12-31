"""issuesmith.gates — unified gate public API with Verdict return type."""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, get_args

from issuesmith.errors import InvalidValueError, IssuesmithError

BASE_CATCH_UP_RULE_IDS: frozenset[str] = frozenset({
    "base_freshness.merge_commit",
    "base_freshness.rebase_conflict",
    "base_freshness.rebase_failed",
})

NON_REPAIRABLE_RULE_IDS: frozenset[str] = frozenset({
    "pr_diff_scope.forbidden_path",
    "base_freshness.fetch_transient_exhausted",
    *BASE_CATCH_UP_RULE_IDS,
})

ENVIRONMENT_RULE_IDS: frozenset[str] = frozenset({
    "tests.environment",
    "tests.timeout",
    "tests.interrupted",
})


def is_non_repairable_rule_id(rule_id: str) -> bool:
    """True for fixed non-repairable rules and review engine/process failures."""
    if rule_id in NON_REPAIRABLE_RULE_IDS:
        return True
    if rule_id in ENVIRONMENT_RULE_IDS:
        return True
    return rule_id.startswith("review.") and rule_id.endswith(
        (".engine_error", ".revert_failed", ".write_failed", _MODEL_UNAVAILABLE)
    )


_MODEL_UNAVAILABLE = ".model_unavailable"


def review_model_unavailable_rule_id(step_id: str) -> str:
    """Rule id raised when the review engine refused an unavailable model."""
    return f"review.{step_id}{_MODEL_UNAVAILABLE}"


def is_review_model_unavailable_rule_id(rule_id: str) -> bool:
    """True for ``review.<step>.model_unavailable``."""
    return (
        rule_id.startswith("review.")
        and rule_id.endswith(_MODEL_UNAVAILABLE)
        and len(rule_id) > len("review.") + len(_MODEL_UNAVAILABLE)
    )


__all__ = [
    "GateBuildContext",
    "GateBuildError",
    "GateEntry",
    "RequiresGate",
    "Violation",
    "PreconditionContext",
    "normalize_allow_path",
    "external_target_state",
    "BASE_CATCH_UP_RULE_IDS",
    "ENVIRONMENT_RULE_IDS",
    "Verdict",
    "is_non_repairable_rule_id",
    "is_review_model_unavailable_rule_id",
    "review_model_unavailable_rule_id",
    "resolve_gate",
    "validate_step_requires",
]

InputKind = Literal["issue", "worktree", "artifact"]


@dataclass(frozen=True)
class Verdict:
    """Uniform gate result: passed flag and human-readable reasons."""

    passed: bool
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class GateBuildContext:
    """Context passed to GateEntry.build when instantiating a gate."""

    worktree_path: Path | None
    allow_paths: list[str]
    base_branch: str
    # Test files repair may edit beyond allow_paths (#3756); consumed by pr_scope.
    derived_allow_paths: tuple[str, ...] = ()
    step_id: str = ""
    variables: Mapping[str, str] = field(default_factory=dict)


class GateBuildError(IssuesmithError, ValueError):
    """Raised by GateEntry.build when the gate cannot be instantiated."""

    code = "CONFIG_ERROR"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or f"fix the gate configuration: {message}",
        )


class RequiresGate(Protocol):
    """Protocol: a gate that can be checked against issue body and labels."""

    def check(self, body: str, labels: list[str]) -> list[Any]: ...


@dataclass(frozen=True)
class GateEntry:
    """Registry entry describing a gate's input_kind and build factory."""

    input_kind: InputKind
    build: Callable[[GateBuildContext], RequiresGate]
    pre_llm: bool = False
    repairable: bool = True

    def __post_init__(self) -> None:
        kinds = get_args(InputKind)
        if self.input_kind not in kinds:
            joined = ", ".join(kinds)
            raise InvalidValueError(
                f"invalid gate input_kind {self.input_kind!r}; expected one of: {joined}",
                hint=f"set input_kind to one of: {joined}",
            )


def _issue_number(ctx: GateBuildContext) -> int | None:
    raw = ctx.variables.get("issue_number")
    if raw is None or raw == "":
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _require_worktree(gate_id: str, ctx: GateBuildContext) -> Path:
    if ctx.worktree_path is None:
        raise GateBuildError(
            f"gate {gate_id!r} requires worktree_path but context has none",
            hint="dispatch with a worktree_path or use an issue-only gate",
        )
    return ctx.worktree_path


def _build_registry() -> dict[str, GateEntry]:
    """Build the unified GATE_REGISTRY from gate modules and gate_rules."""
    from issuesmith.gate_rules.deps_format import DepsFormatRules
    from issuesmith.gates.ac_contract import AcContractGate
    from issuesmith.gates.dep import DepsGate
    from issuesmith.gates.pr_scope import PrScopeGate
    from issuesmith.gates.scope import ScopeGate
    from issuesmith.gates.worktree import WORKTREE_GATES

    registry: dict[str, GateEntry] = {}

    # Issue-kind gate: deps.
    registry["deps"] = GateEntry(
        input_kind="issue",
        build=lambda ctx: DepsGate(issue_number=_issue_number(ctx)),
    )
    registry["deps_format"] = GateEntry(
        input_kind="issue",
        build=lambda ctx: DepsFormatRules(_issue_number(ctx)),
    )

    # Worktree gates defined in gates/worktree.py.
    # pre_llm=True: evaluated before LLM in run_guarded --requires-step
    # repairable=False: violation triggers andon(decision) instead of repair loop
    _PRE_LLM_GATES = frozenset({"base_freshness"})

    for gate_id, factory in WORKTREE_GATES.items():
        def _make_worktree_build(f=factory, gid=gate_id):
            def _build(ctx: GateBuildContext) -> RequiresGate:
                p = _require_worktree(gid, ctx)
                return f(p, ctx.allow_paths, ctx.base_branch)
            return _build
        registry[gate_id] = GateEntry(
            input_kind="worktree",
            build=_make_worktree_build(),
            pre_llm=gate_id in _PRE_LLM_GATES,
        )

    # scope and pr_scope: issue-authored adapters that wrap worktree operations.
    def _build_scope(ctx: GateBuildContext) -> RequiresGate:
        p = _require_worktree("scope", ctx)
        return ScopeGate(p, ctx.allow_paths)

    def _build_pr_scope(ctx: GateBuildContext) -> RequiresGate:
        p = _require_worktree("pr_scope", ctx)
        return PrScopeGate(
            p, ctx.allow_paths, ctx.base_branch,
            derived_allow_paths=list(ctx.derived_allow_paths),
        )

    registry["scope"] = GateEntry(input_kind="worktree", build=_build_scope)
    registry["pr_scope"] = GateEntry(input_kind="worktree", build=_build_pr_scope)

    def _build_ac_contract(ctx: GateBuildContext) -> RequiresGate:
        p = _require_worktree("ac_contract", ctx)
        return AcContractGate(p)

    registry["ac_contract"] = GateEntry(
        input_kind="worktree",
        build=_build_ac_contract,
    )

    # Gate rules registered in the rule-class GATE_REGISTRY (via import issuesmith.gate_rules).
    import issuesmith.gate_rules  # noqa: F401 — triggers registration side effects
    from issuesmith.gate_registry import GATE_REGISTRY as _IMPL_REG

    def _make_rule_build(cls: Any) -> Callable[[GateBuildContext], RequiresGate]:
        def _build(ctx: GateBuildContext) -> RequiresGate:
            gate: RequiresGate = cls()
            return gate
        return _build

    # scope_breadth: pre_llm=True (checked before LLM), repairable=False (scope too large → split/reject)
    _ISSUE_PRE_LLM_NON_REPAIRABLE = frozenset(
        {"scope_breadth", "allow_paths_forbidden"}
    )

    for gate_id, cls in _IMPL_REG.items():
        if gate_id not in registry:
            registry[gate_id] = GateEntry(
                input_kind="issue",
                build=_make_rule_build(cls),
                pre_llm=gate_id in _ISSUE_PRE_LLM_NON_REPAIRABLE,
                repairable=gate_id not in _ISSUE_PRE_LLM_NON_REPAIRABLE,
            )

    return registry


# Build the registry at module load time.
GATE_REGISTRY: dict[str, GateEntry] = _build_registry()


def _step_bound_gates() -> dict[str, GateEntry]:
    """Gates that need step_id / step config; omitted from GATE_REGISTRY smoke tests."""
    from issuesmith.gates.review import build_review_gate

    return {
        "review": GateEntry(
            input_kind="worktree",
            build=build_review_gate,
            pre_llm=False,
            repairable=True,
        ),
    }


STEP_BOUND_GATES: dict[str, GateEntry] = _step_bound_gates()


def resolve_gate(gate_id: str) -> GateEntry:
    """Resolve a registry id or module.path:attr to a GateEntry."""
    from issuesmith.config import ConfigError  # noqa: PLC0415 - config must not import gates
    from issuesmith.gate_registry import EXTERNAL_GATE_REF_RE, unknown_gate_hint  # noqa: PLC0415

    hint = f"{unknown_gate_hint()}; or module.path:ATTR"

    if ":" not in gate_id:
        entry = GATE_REGISTRY.get(gate_id)
        if entry is None:
            entry = STEP_BOUND_GATES.get(gate_id)
        if entry is None:
            raise ConfigError(
                f"unknown gate id {gate_id!r}",
                code="CONFIG_UNKNOWN_GATE",
                hint=hint,
            )
        return entry

    if not EXTERNAL_GATE_REF_RE.fullmatch(gate_id):
        raise ConfigError(
            f"invalid external gate reference {gate_id!r}",
            code="CONFIG_UNKNOWN_GATE",
            hint=hint,
        )

    module_path, attr = gate_id.split(":", 1)
    try:
        mod = importlib.import_module(module_path)
    except InvalidValueError as exc:
        raise ConfigError(
            f"cannot resolve gate {gate_id!r}: {exc}", code="CONFIG_ERROR", hint=exc.hint
        ) from exc
    except ImportError as exc:
        mod_name = getattr(exc, "name", module_path)
        raise ConfigError(
            f"cannot resolve gate {gate_id!r}: module {mod_name!r} not found",
            code="CONFIG_UNKNOWN_GATE",
            hint=hint,
        ) from exc

    try:
        obj = getattr(mod, attr)
    except InvalidValueError as exc:
        raise ConfigError(
            f"cannot resolve gate {gate_id!r}: {exc}", code="CONFIG_ERROR", hint=exc.hint
        ) from exc
    except AttributeError:
        raise ConfigError(
            f"cannot resolve gate {gate_id!r}: attribute {attr!r} not found",
            code="CONFIG_UNKNOWN_GATE",
            hint=hint,
        )

    if not isinstance(obj, GateEntry):
        raise ConfigError(
            f"cannot resolve gate {gate_id!r}: attribute {attr!r} is not a GateEntry",
            code="CONFIG_UNKNOWN_GATE",
            hint=hint,
        )
    return obj


# Import after registry is built to avoid circular-import issues.
from issuesmith.gate_registry import Violation  # noqa: E402
from issuesmith.gates.worktree import external_target_state  # noqa: E402
from issuesmith.pr_scope import normalize_allow_path  # noqa: E402
from issuesmith.preconditions import PreconditionContext  # noqa: E402


def validate_step_requires(steps: "Mapping[str, Any]") -> None:
    """Validate ``StepConfig.requires``, ``recheck``, and ``accepts`` against GATE_REGISTRY.

    Unknown gate ids and input_kind mismatches are checked for both fields using the
    same rules. Kept out of ``config.load_config`` so loading the config never imports
    the gate registry. Raises ``issuesmith.config.ConfigError``.
    Call from doctor, dispatch and ``config show``.
    """
    from issuesmith.config import ConfigError  # noqa: PLC0415 - config must not import gates

    for step_id, step in steps.items():
        input_kind = getattr(step, "input_kind", "issue")
        for field_name in ("requires", "recheck", "accepts"):
            gate_ids = tuple(getattr(step, field_name, ()) or ())
            if not gate_ids:
                continue
            for gate_id in gate_ids:
                try:
                    resolve_gate(gate_id)
                except ConfigError as exc:
                    raise ConfigError(
                        f"steps.{step_id}.{field_name}: {exc.message}",
                        code=exc.code,
                        hint=exc.hint,
                    ) from exc
            loc = (
                f"steps.{step_id}"
                if field_name == "requires"
                else f"steps.{step_id}.{field_name}"
            )
            for gate_id in gate_ids:
                if (
                    gate_id == "review"
                    and getattr(step, "review", None) is None
                    and getattr(step, "requires_declared", False)
                ):
                    raise ConfigError(
                        f"steps.{step_id}: gate 'review' requires"
                        f" steps.{step_id}.review"
                    )
                gate_input_kind = resolve_gate(gate_id).input_kind
                if gate_input_kind == "worktree" and input_kind != "worktree":
                    raise ConfigError(
                        f"{loc}: worktree gate {gate_id!r} can only be used"
                        f" in worktree steps, but step input_kind={input_kind!r}"
                    )
                if gate_input_kind == "artifact" and input_kind != "artifact":
                    raise ConfigError(
                        f"{loc}: artifact gate {gate_id!r} can only be used"
                        f" in artifact steps, but step input_kind={input_kind!r}"
                    )
                if gate_input_kind == "issue" and input_kind == "artifact":
                    raise ConfigError(
                        f"{loc}: issue gate {gate_id!r} cannot be used"
                        f" in artifact steps"
                    )
