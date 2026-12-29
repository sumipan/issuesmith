"""Tie the bundled file schemas to their loaders.

The repository has no JSON Schema validator, so this module holds a small one for
exactly the keywords the bundled schemas use. A guard test fails on any other
keyword, so the validator never skips a rule silently.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith import context_hook, lanes, language, target_checks
from issuesmith.config import get_config
from issuesmith.schemas import SCHEMA_NAMES, load_schema

_NEW_SCHEMAS = ("lanes-ledger", "target-checks", "language-pack", "issue-metadata")

_ANNOTATIONS = frozenset({"$schema", "$id", "title", "description", "examples", "default"})
_VALIDATED = frozenset(
    {
        "type", "properties", "additionalProperties", "required", "items", "enum",
        "pattern", "minLength", "minItems", "maxItems", "anyOf", "oneOf", "if", "then",
    }
)
_SUPPORTED_KEYWORDS = _ANNOTATIONS | _VALIDATED

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def validate(instance: Any, schema: dict, path: str = "$") -> list[str]:
    """Return the violations of ``instance`` against ``schema`` (empty when valid)."""
    errors: list[str] = []
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](instance) for t in types):
            return [f"{path}: expected {types}, got {type(instance).__name__}"]
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: {instance!r} does not match {schema['pattern']!r}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors += validate(item, schema["items"], f"{path}[{i}]")
    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required key {key!r}")
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                errors += validate(value, props[key], f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unknown key {key!r}")
            elif isinstance(extra, dict):
                errors += validate(value, extra, f"{path}.{key}")
    if "anyOf" in schema and not any(not validate(instance, s, path) for s in schema["anyOf"]):
        errors.append(f"{path}: matches none of anyOf")
    if "oneOf" in schema:
        matched = sum(1 for s in schema["oneOf"] if not validate(instance, s, path))
        if matched != 1:
            errors.append(f"{path}: matches {matched} of oneOf, expected 1")
    if "if" in schema and not validate(instance, schema["if"], path) and "then" in schema:
        errors += validate(instance, schema["then"], path)
    return errors


def _walk(node: Any, path: str):
    """Yield (path, schema node) for every schema node, descending only where the validator does."""
    if not isinstance(node, dict):
        return
    yield path, node
    for key, child in node.get("properties", {}).items():
        yield from _walk(child, f"{path}.{key}")
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        yield from _walk(extra, f"{path}.*")
    if "items" in node:
        yield from _walk(node["items"], f"{path}[]")
    for combiner in ("anyOf", "oneOf"):
        for entry in node.get(combiner, []):
            yield from _walk(entry, path)
    for branch in ("if", "then"):
        if branch in node:
            yield from _walk(node[branch], f"{path}<{branch}>")


def _object_levels(node: Any, path: str = ""):
    """Yield (path, node) for every node that has a ``properties`` mapping, skipping if/then."""
    if not isinstance(node, dict):
        return
    if isinstance(node.get("properties"), dict):
        yield path, node
        for key, child in node["properties"].items():
            yield from _object_levels(child, f"{path}.{key}" if path else key)
    if isinstance(node.get("additionalProperties"), dict):
        yield from _object_levels(node["additionalProperties"], f"{path}.*" if path else "*")
    if "items" in node:
        yield from _object_levels(node["items"], f"{path}[]")
    for combiner in ("anyOf", "oneOf"):
        for entry in node.get(combiner, []):
            yield from _object_levels(entry, path)


_SCOPE_GATE_KEYS = frozenset({"enabled", "max_files", "max_lines", "hard_max_files"})
_TARGET_ENTRY_KEYS = frozenset({"repo", "primary", "base", "allow_paths"})

_LEVELS: dict[str, dict[str, frozenset[str]]] = {
    "lanes-ledger": {"": lanes.LEDGER_KEYS},
    "target-checks": {
        "": target_checks._TOP_KEYS,
        "lint": target_checks._LINT_KEYS,
        "test": target_checks._TEST_KEYS,
        "setup": target_checks._SETUP_KEYS,
        "version": target_checks._VERSION_KEYS,
    },
    "language-pack": {
        "": frozenset(language.FIELD_NAMES),
        "sections": frozenset(language._SECTION_KEYS),
        "messages": frozenset(language.EN.messages),
    },
    "issue-metadata": {
        "": context_hook.ISSUE_METADATA_KEYS,
        "scope_gate": _SCOPE_GATE_KEYS,
        "targets[]": _TARGET_ENTRY_KEYS,
    },
}
_OPEN_LEVELS = {("issue-metadata", ""), ("issue-metadata", "scope_gate"), ("issue-metadata", "targets[]")}


@pytest.fixture(params=_NEW_SCHEMAS)
def name(request) -> str:
    return request.param


def test_schema_names_register_the_new_schemas():
    assert SCHEMA_NAMES == ("issuesmith-config", *_NEW_SCHEMAS)


def test_schema_header_and_examples(name):
    schema = load_schema(name)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    for key in ("$id", "title", "description"):
        assert schema[key]
    assert schema["type"] == "object"
    assert isinstance(schema["examples"], list) and schema["examples"]


def test_keyword_guard(name):
    for path, node in _walk(load_schema(name), ""):
        assert "$ref" not in node, f"{name} {path!r} uses $ref"
        unknown = set(node) - _SUPPORTED_KEYWORDS
        # Under "properties" the keys are property names, not keywords; _walk never yields those maps.
        assert not unknown, f"{name} {path!r} uses keywords the validator lacks: {sorted(unknown)}"


def test_keyword_guard_fails_on_unsupported_keyword():
    schema = {"type": "object", "properties": {"a": {"type": "string", "format": "uri"}}}
    found = [p for p, n in _walk(schema, "") if set(n) - _SUPPORTED_KEYWORDS]
    assert found == [".a"]


@pytest.mark.parametrize("schema_name", sorted(_LEVELS))
def test_levels_match_loader_constants(schema_name):
    levels = dict(_object_levels(load_schema(schema_name)))
    mapped = _LEVELS[schema_name]
    assert set(levels) == set(mapped), (
        f"schema levels without a constant: {sorted(set(levels) - set(mapped))}; "
        f"mapped paths missing from schema: {sorted(set(mapped) - set(levels))}"
    )
    for path, keys in mapped.items():
        schema_keys = set(levels[path]["properties"])
        assert schema_keys == set(keys), (
            f"{schema_name} level {path!r}: only in schema: {sorted(schema_keys - set(keys))}; "
            f"only in loader: {sorted(set(keys) - schema_keys)}"
        )
        closed = levels[path].get("additionalProperties")
        if (schema_name, path) in _OPEN_LEVELS:
            assert "additionalProperties" not in levels[path] or closed is not False
        else:
            assert closed is False, f"{schema_name} level {path!r} must set additionalProperties: false"


def test_language_pack_tuple_lengths_and_minimums():
    props = load_schema("language-pack")["properties"]
    for key, length in language._TUPLE_LENGTHS.items():
        assert props[key]["minItems"] == props[key]["maxItems"] == length
    for key in ("delete_words", "new_words", "vague_ac_words"):
        assert props[key]["minItems"] == 1 and props[key]["items"]["minLength"] == 1


# --- examples: validator and loader -------------------------------------------------


def _examples(schema_name: str):
    return load_schema(schema_name)["examples"]


@pytest.mark.parametrize("index", range(2))
def test_ledger_examples(index, tmp_path):
    example = _examples("lanes-ledger")[index]
    assert validate(example, load_schema("lanes-ledger")) == []
    path = tmp_path / "ledger.yaml"
    path.write_text(yaml.safe_dump(example))
    lanes.load_ledger(path)


@pytest.mark.parametrize("index", range(2))
def test_checks_examples(index):
    example = _examples("target-checks")[index]
    assert validate(example, load_schema("target-checks")) == []
    target_checks.parse_target_checks(yaml.safe_dump(example))


@pytest.mark.parametrize("index", range(2))
def test_language_pack_examples(index):
    example = _examples("language-pack")[index]
    assert validate(example, load_schema("language-pack")) == []
    language.language_pack_from_mapping(example)


@pytest.fixture
def supported(tmp_config):
    data = yaml.safe_load(tmp_config.read_text())
    data["supported_repos"] = sorted({*data.get("supported_repos", []), "example/target-repo"})
    tmp_config.write_text(yaml.safe_dump(data))
    from issuesmith.config import reset_config_cache

    reset_config_cache()
    assert "example/target-repo" in get_config().supported_repos


@pytest.mark.parametrize("index", range(2))
def test_issue_metadata_examples(index, supported):
    example = _examples("issue-metadata")[index]
    assert validate(example, load_schema("issue-metadata")) == []
    body = "```yaml\n" + yaml.safe_dump(example) + "```\n\nDesign.\n"
    parsed = context_hook.parse_issue_metadata(body)
    assert context_hook.validate_issue_metadata(parsed) == []


def test_english_pack_file_passes_schema():
    text = (Path(language.__file__).parent / "lang" / "en.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    # en.yaml also holds messages read directly by context_hook and the review step;
    # the language pack loader does not own them, so they are not part of the pack schema.
    owned = {k: v for k, v in data["messages"].items() if k in language.EN.messages}
    foreign = set(data["messages"]) - set(owned)
    assert all(k.startswith(("context_hook.", "review.")) for k in foreign), sorted(foreign)
    assert validate({**data, "messages": owned}, load_schema("language-pack")) == []


def test_ledger_forms_accepted_by_schema_and_loader(tmp_path):
    schema = load_schema("lanes-ledger")
    for doc in ({"lanes": {"a": [1, "2"], "b": None}}, {"hold": ["3"]}, {}):
        assert validate(doc, schema) == []
        path = tmp_path / "l.yaml"
        path.write_text(yaml.safe_dump(doc))
        lanes.load_ledger(path)


def test_checks_junit_report_accepted():
    doc = {"test": {"command": ["t"], "report": "junit", "report_path": "r.xml"}}
    assert validate(doc, load_schema("target-checks")) == []
    target_checks.parse_target_checks(yaml.safe_dump(doc))


def test_checks_report_pairing_rejected():
    schema = load_schema("target-checks")
    assert validate({"test": {"report": "junit"}}, schema)
    assert validate({"test": {"report_path": "r.xml"}}, schema)
    assert validate({"version": {"bump_command": ["x"]}}, schema)


def test_language_pack_single_message_accepted():
    doc = {"messages": {"andon.answered": "done {andon_id} {action}"}}
    assert validate(doc, load_schema("language-pack")) == []
    language.language_pack_from_mapping(doc)


def test_issue_metadata_unknown_key_accepted(supported):
    doc = {"target_repo": "example/target-repo", "allow_paths": ["src/**"], "extra": 1}
    assert validate(doc, load_schema("issue-metadata")) == []
    body = "```yaml\n" + yaml.safe_dump(doc) + "```\n"
    assert context_hook.validate_issue_metadata(context_hook.parse_issue_metadata(body)) == []


# --- negative: the validator rejects ---------------------------------------------------


def test_validator_rejects_unknown_key_at_closed_level():
    assert validate({"nope": 1}, load_schema("lanes-ledger"))
    assert validate({"test": {"nope": 1}}, load_schema("target-checks"))


def test_validator_rejects_wrong_type():
    assert validate({"hold": "x"}, load_schema("lanes-ledger"))
    assert validate({"lanes": {"a": ["x"]}}, load_schema("lanes-ledger"))
    assert validate({"allow_paths": 3}, load_schema("issue-metadata"))
    assert validate({"sub_plan_columns": ["a"]}, load_schema("language-pack"))


# --- issuesmith-config ------------------------------------------------------------------


def _bundled_develop_config() -> dict:
    import issuesmith.lines.develop as develop

    path = Path(develop.__file__).parent / "files" / "issuesmith.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_bundled_develop_config_passes_config_schema():
    assert validate(_bundled_develop_config(), load_schema("issuesmith-config")) == []


def test_config_schema_forbidden_pr_paths_except_is_a_list():
    schema = load_schema("issuesmith-config")
    base = _bundled_develop_config()
    assert validate({**base, "forbidden_pr_paths_except": ["a/**"]}, schema) == []
    assert validate({**base, "forbidden_pr_paths_except": {"a": "b"}}, schema)


def test_config_schema_rejects_wrong_scalar_types():
    schema = load_schema("issuesmith-config")
    base = _bundled_develop_config()
    assert validate({**base, "steps": {"x": {"module": 3}}}, schema)
    assert validate({**base, "steps": {"x": {"module": None}}}, schema) == []
    assert validate({**base, "metrics": {"done_step": 3}}, schema)
    assert validate({**base, "metrics": {"done_step": None}}, schema) == []


@pytest.mark.parametrize("route", [[["claude"]], [["claude", 4.7]], []])
def test_config_schema_rejects_bad_engine_routes(route):
    schema = load_schema("issuesmith-config")
    base = _bundled_develop_config()
    assert validate({**base, "engines": {"x": {"heavy": route}}}, schema)
    good = {**base, "engines": {"x": {"heavy": [["claude", "4.7"]], "light": None}}}
    assert validate(good, schema) == []
