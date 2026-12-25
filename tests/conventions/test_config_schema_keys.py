"""Tie the config JSON Schema levels to the allowed-key constants in issuesmith.config."""

import json

import pytest

from issuesmith import config

_SCHEMA_REL = "src/issuesmith/schemas/issuesmith-config.schema.json"

_LEVEL_CONSTANTS: dict[str, frozenset[str]] = {
    "": config._TOP_LEVEL_CONFIG_KEYS,
    "andon": config._ANDON_KEYS,
    "andon.auto_answer[]": config._AUTO_ANSWER_RULE_KEYS,
    "andon.auto_answer[].match": config._AUTO_ANSWER_MATCH_KEYS,
    "andon.diagnose": config._ANDON_DIAGNOSE_KEYS,
    "andon.agent_answer": config._ANDON_AGENT_ANSWER_KEYS,
    "api_brake": config._API_BRAKE_KEYS,
    "concurrency": config._CONCURRENCY_OVERLAY_KEYS,
    "derived_allow": config._DERIVED_ALLOW_KEYS,
    "engines.*": config._ENGINE_ROLE_KEYS,
    "metrics": config._METRICS_KEYS,
    "milestone_chain": config._MILESTONE_CHAIN_KEYS,
    "observe": config._OBSERVE_KEYS,
    "observe.main_health": config._MAIN_HEALTH_KEYS,
    "observe.workflows[]": config._OBSERVE_WORKFLOW_KEYS,
    "paths": config._PATHS_CONFIG_KEYS,
    "phases[]": config._PHASE_KEYS,
    "scope_gate": config._SCOPE_GATE_KEYS,
    "scope_size": config._SCOPE_SIZE_KEYS,
    "steps.*": config._STEP_CONFIG_KEYS,
    "steps.*.repair": config._REPAIR_KEYS,
    "steps.*.review": config._REVIEW_KEYS,
    "steps.*.tier": config._TIER_KEYS,
    "version": config._VERSION_KEYS,
}

_EXCLUDED_LEVELS = frozenset()


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _object_levels(node, path):
    """Yield (path, node) for every schema node that has a ``properties`` mapping."""
    if not isinstance(node, dict):
        return
    assert "$ref" not in node, (
        f"schema node at {path!r} uses $ref; extend _object_levels to resolve it "
        "so that no level is skipped silently"
    )
    props = node.get("properties")
    if isinstance(props, dict):
        yield path, node
        for key, child in props.items():
            yield from _object_levels(child, _join(path, key))
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        yield from _object_levels(extra, _join(path, "*"))
    if "items" in node:
        yield from _object_levels(node["items"], f"{path}[]")
    for combiner in ("oneOf", "anyOf", "allOf"):
        for entry in node.get(combiner, []):
            yield from _object_levels(entry, path)


@pytest.fixture(scope="module")
def schema(pytestconfig):
    return json.loads((pytestconfig.rootpath / _SCHEMA_REL).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def levels(schema):
    return dict(_object_levels(schema, ""))


def _level(levels, path):
    assert path in levels, f"schema has no object level with properties at {path!r}"
    return levels[path]


@pytest.mark.parametrize("path", sorted(_LEVEL_CONSTANTS))
def test_schema_level_properties_match_config_constant(levels, path):
    schema_keys = set(_level(levels, path)["properties"])
    constant_keys = set(_LEVEL_CONSTANTS[path])
    assert schema_keys == constant_keys, (
        f"level {path!r}: only in schema: {sorted(schema_keys - constant_keys)}; "
        f"only in config constant: {sorted(constant_keys - schema_keys)}"
    )


@pytest.mark.parametrize("path", sorted(_LEVEL_CONSTANTS))
def test_schema_level_rejects_additional_properties(levels, path):
    assert _level(levels, path).get("additionalProperties") is False, (
        f"level {path!r} must set additionalProperties: false"
    )


def test_every_schema_object_level_has_a_constant(schema):
    found = {p for p, _ in _object_levels(schema, "")} - _EXCLUDED_LEVELS
    mapped = set(_LEVEL_CONSTANTS)
    assert found == mapped, (
        f"schema levels without a constant: {sorted(found - mapped)}; "
        f"mapped paths missing from schema: {sorted(mapped - found)}"
    )
