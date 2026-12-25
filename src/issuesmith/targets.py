"""targets.py — multi-target Issue model (#2866)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from issuesmith.ac_contract import AcContractError, extract_contract_from_body
from issuesmith.errors import InvalidValueError

ContractDict = dict[str, list[str]]

AC_TARGETS_HINT = (
    "acceptance criteria `targets` must be a list of mappings like "
    "`- repo: owner/name` with an optional `contract:` mapping"
)
AC_CONTRACT_HINT = (
    "each acceptance criteria `targets` entry's `contract` must be a mapping "
    "of contract keys to path lists, e.g. `contract: {paths_must_exist: [src/x.py]}`"
)
METADATA_TARGETS_HINT = (
    "metadata `targets` must be a non-empty list of mappings, each with "
    "`repo` and `allow_paths`, and exactly one with `primary: true`"
)
METADATA_PRIMARY_HINT = (
    "mark exactly one metadata `targets` entry with `primary: true`; "
    "the other entries omit `primary` or set it to false"
)


@dataclass(frozen=True)
class Target:
    repo: str
    base: str
    allow_paths: tuple[str, ...]
    contract: dict[str, list[str]]
    primary: bool


def normalize_allow_paths(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,)
    return tuple(str(p) for p in raw)


def companion_allow_paths_raw(body_metadata: dict[str, Any]) -> list[Any]:
    """YAML host_allow_paths as a list (other keys are ignored)."""
    raw = body_metadata.get("host_allow_paths") or []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return raw
    return []


def _empty_contract() -> ContractDict:
    return {}


def _parse_ac_contracts(body: str | None) -> tuple[dict[str, ContractDict] | None, ContractDict]:
    """Split the acceptance-criteria YAML into the legacy contract and per-repo contracts."""
    if not body:
        return None, _empty_contract()
    try:
        ac = extract_contract_from_body(body)
    except AcContractError:
        # Broken contract is reported by AC gates; targets carry no contract paths.
        return None, _empty_contract()
    if not ac:
        return None, _empty_contract()
    if "targets" not in ac:
        return None, {k: list(v) if isinstance(v, list) else v for k, v in ac.items()}

    raw_targets = ac["targets"]
    if not isinstance(raw_targets, list):
        raise InvalidValueError("acceptance criteria targets must be a list", hint=AC_TARGETS_HINT)

    per_repo: dict[str, ContractDict] = {}
    for item in raw_targets:
        if not isinstance(item, dict):
            raise InvalidValueError("each acceptance criteria targets entry must be a dict", hint=AC_TARGETS_HINT)
        repo = item.get("repo")
        if not repo:
            raise InvalidValueError("each acceptance criteria targets entry needs a repo", hint=AC_TARGETS_HINT)
        contract = item.get("contract", {})
        if not isinstance(contract, dict):
            raise InvalidValueError("contract must be a dict", hint=AC_CONTRACT_HINT)
        per_repo[str(repo)] = {
            k: list(v) if isinstance(v, list) else v for k, v in contract.items()
        }

    legacy = {
        k: list(v) if isinstance(v, list) else v
        for k, v in ac.items()
        if k != "targets"
    }
    return per_repo, legacy


def _contract_for_repo(
    repo: str,
    per_repo: dict[str, ContractDict] | None,
    legacy: ContractDict,
    *,
    primary: bool,
) -> ContractDict:
    if per_repo is not None:
        return dict(per_repo.get(repo, _empty_contract()))
    if primary:
        return dict(legacy)
    return _empty_contract()


def _targets_from_metadata_list(
    raw_targets: list[Any],
    *,
    base: str,
    per_repo: dict[str, ContractDict] | None,
    legacy: ContractDict,
) -> list[Target]:
    if not raw_targets:
        raise InvalidValueError("metadata targets is empty", hint=METADATA_TARGETS_HINT)

    built: list[Target] = []
    primary_count = 0
    for item in raw_targets:
        if not isinstance(item, dict):
            raise InvalidValueError("each metadata targets entry must be a dict", hint=METADATA_TARGETS_HINT)
        repo = str(item.get("repo", ""))
        if not repo:
            raise InvalidValueError("each metadata targets entry needs a repo", hint=METADATA_TARGETS_HINT)
        primary = bool(item.get("primary", False))
        if primary:
            primary_count += 1
        target_base = str(item.get("base", base))
        allow_paths = normalize_allow_paths(item.get("allow_paths", ()))
        built.append(
            Target(
                repo=repo,
                base=target_base,
                allow_paths=allow_paths,
                contract=_contract_for_repo(
                    repo, per_repo, legacy, primary=primary
                ),
                primary=primary,
            )
        )

    if primary_count != 1:
        raise InvalidValueError(
            f"exactly one target must have primary=True (got {primary_count})",
            hint=METADATA_PRIMARY_HINT,
        )

    built.sort(key=lambda t: (not t.primary, t.repo))
    return built


def targets_from_issue(
    body_metadata: dict,
    *,
    issue_repo: str,
    body: str | None = None,
) -> list[Target]:
    """Build the Target list from the Issue body's YAML metadata.

    The primary=True target comes first, secondaries follow. len >= 1.
    Exactly one target has primary=True; zero or two or more raise InvalidValueError (a ValueError).
    """
    base = str(body_metadata.get("base_branch", "main"))
    per_repo, legacy = _parse_ac_contracts(body)

    if "targets" in body_metadata:
        raw = body_metadata["targets"]
        if not isinstance(raw, list):
            raise InvalidValueError("metadata targets must be a list", hint=METADATA_TARGETS_HINT)
        return _targets_from_metadata_list(
            raw, base=base, per_repo=per_repo, legacy=legacy
        )

    target_repo = str(body_metadata.get("target_repo", "") or "")
    if target_repo and target_repo == issue_repo:
        target_repo = ""

    allow_paths = normalize_allow_paths(body_metadata.get("allow_paths", []))
    host_allow_paths = normalize_allow_paths(
        companion_allow_paths_raw(body_metadata)
    )

    if not target_repo:
        return [
            Target(
                repo=issue_repo,
                base=base,
                allow_paths=allow_paths,
                contract=_contract_for_repo(
                    issue_repo, per_repo, legacy, primary=True
                ),
                primary=True,
            )
        ]

    primary = Target(
        repo=target_repo,
        base=base,
        allow_paths=allow_paths,
        contract=_contract_for_repo(target_repo, per_repo, legacy, primary=True),
        primary=True,
    )

    if not host_allow_paths:
        return [primary]

    secondary = Target(
        repo=issue_repo,
        base=base,
        allow_paths=host_allow_paths,
        contract=_contract_for_repo(issue_repo, per_repo, legacy, primary=False),
        primary=False,
    )
    return [primary, secondary]
