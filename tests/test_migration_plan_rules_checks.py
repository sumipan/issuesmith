"""Behaviour tests for the ``migration_plan`` gate rules.

Covers ``MigrationPlanRules`` (through ``collect_violations``),
``post_merge_schema_errors`` and ``ac_contract_has_test_path``.
"""

from __future__ import annotations

import pytest
import yaml

from issuesmith import env
from issuesmith.config import get_config, reset_config_cache
from issuesmith.gate_rules.migration_plan_rules import (
    ac_contract_has_test_path,
    post_merge_schema_errors,
)
from issuesmith.step_verify import collect_violations

PREFIX = "migration_plan."
LABELS = ["scope:migration"]

VALID_POST_MERGE = [
    {"kind": "stable_install", "repo": "o/r", "path": "/var/tmp/r"},
    {"kind": "tag", "repo": "o/r", "tag": "v0.1.0"},
    {"kind": "restart", "processes": ["worker"]},
    {"kind": "manual_check", "description": "check the preflight output"},
]


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch):
    external = tmp_path / "external"
    external.mkdir()
    cfg = {
        "repo": "example/repo",
        "supported_repos": ["example/repo"],
        "steps": {
            "design": {"module": "issuesmith.lines.develop.design", "verify": "design_doc"},
        },
        "phases": [
            {"name": "design", "role": "design", "entry_step": "design", "handler": "design"},
        ],
        "paths": {
            "metrics": str(tmp_path / "jobs/metrics.jsonl"),
            "queue": str(tmp_path / "jobs/queue.jsonl"),
            "queue_state": str(tmp_path / "jobs/state.json"),
            "queue_lock": str(tmp_path / "jobs/queue.lock"),
            "exec_jsonl": str(tmp_path / "jobs/exec.jsonl"),
            "done_dir": str(tmp_path / "jobs/done"),
            "external_dir": str(external),
        },
    }
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv(env.CONFIG, str(path))
    reset_config_cache()
    yield
    reset_config_cache()


def _sec(name: str) -> str:
    return get_config().sections[name]


def _body(
    *,
    migration: bool = True,
    survey: bool = True,
    contract: dict | None = None,
    raw_yaml: str | None = None,
) -> str:
    if contract is None:
        contract = {
            "paths_must_exist": ["tests/test_x_migration.py"],
            "post_merge": VALID_POST_MERGE,
            "removed_trees": ["tools/old"],
        }
    parts = ["## Background\n\ntext\n"]
    if migration:
        parts.append(f"## {_sec('migration')}\n\n```bash\necho hi\n```\n")
    if survey:
        parts.append(f"### {_sec('migration_state_survey')}\n\n- state: (none)\n")
    text = raw_yaml if raw_yaml is not None else yaml.safe_dump(contract)
    parts.append(f"## {_sec('acceptance_criteria')}\n\n```yaml\n{text}\n```\n")
    return "\n".join(parts)


def _ids(body: str, labels: list[str] = LABELS) -> set[str]:
    return {
        v.rule_id for v in collect_violations(body, labels) if v.rule_id.startswith(PREFIX)
    }


def test_complete_body_has_no_violation():
    assert _ids(_body()) == set()


def test_unlabelled_issue_gets_none_even_when_everything_is_missing():
    body = _body(migration=False, survey=False, raw_yaml="other: 1")
    assert _ids(body, []) == set()
    assert _ids(body, ["scope:other"]) == set()


def test_missing_migration_section():
    assert _ids(_body(migration=False)) == {PREFIX + "migration_procedure_missing"}


def test_missing_state_survey():
    assert _ids(_body(survey=False)) == {PREFIX + "state_survey_missing"}


def test_empty_state_survey_counts_as_missing():
    body = _body(survey=False) + f"\n### {_sec('migration_state_survey')}\n\n"
    # the survey heading sits after the AC section here, with an empty body
    assert PREFIX + "state_survey_missing" in _ids(body)


def test_missing_test_path_in_paths_must_exist():
    contract = {
        "paths_must_exist": ["src/x.py"],
        "post_merge": VALID_POST_MERGE,
        "removed_trees": [],
    }
    assert _ids(_body(contract=contract)) == {PREFIX + "verification_test_missing"}


def test_missing_post_merge_key():
    contract = {"paths_must_exist": ["tests/t.py"], "removed_trees": []}
    assert _ids(_body(contract=contract)) == {PREFIX + "post_merge_missing"}


def test_missing_removed_trees_key():
    contract = {"paths_must_exist": ["tests/t.py"], "post_merge": VALID_POST_MERGE}
    assert _ids(_body(contract=contract)) == {PREFIX + "removed_trees_missing"}


def test_malformed_post_merge():
    contract = {
        "paths_must_exist": ["tests/t.py"],
        "post_merge": [{"kind": "bogus"}],
        "removed_trees": [],
    }
    assert _ids(_body(contract=contract)) == {PREFIX + "post_merge_schema"}


def test_malformed_removed_trees():
    contract = {
        "paths_must_exist": ["tests/t.py"],
        "post_merge": VALID_POST_MERGE,
        "removed_trees": [1, "tools/ok"],
    }
    assert _ids(_body(contract=contract)) == {PREFIX + "removed_trees_schema"}


def test_removed_trees_not_a_list_is_malformed():
    contract = {
        "paths_must_exist": ["tests/t.py"],
        "post_merge": VALID_POST_MERGE,
        "removed_trees": "tools/old",
    }
    assert _ids(_body(contract=contract)) == {PREFIX + "removed_trees_schema"}


def test_everything_missing_reports_every_missing_part():
    ids = _ids(_body(migration=False, survey=False, raw_yaml="other: 1"))
    assert ids == {
        PREFIX + "migration_procedure_missing",
        PREFIX + "state_survey_missing",
        PREFIX + "verification_test_missing",
        PREFIX + "post_merge_missing",
        PREFIX + "removed_trees_missing",
    }


def test_post_merge_valid_list_has_no_errors():
    assert post_merge_schema_errors(VALID_POST_MERGE) == []
    assert post_merge_schema_errors([]) == []


@pytest.mark.parametrize("value", [None, "tag", {"kind": "tag"}, 3])
def test_post_merge_non_list_is_one_problem(value):
    assert len(post_merge_schema_errors(value)) == 1


def test_post_merge_item_not_a_dict():
    assert len(post_merge_schema_errors(["stable_install"])) == 1


@pytest.mark.parametrize("kind", ["bogus", None, 5])
def test_post_merge_unknown_kind(kind):
    assert len(post_merge_schema_errors([{"kind": kind}])) == 1


def test_post_merge_missing_fields_one_problem_each():
    assert len(post_merge_schema_errors([{"kind": "stable_install"}])) == 2
    assert len(post_merge_schema_errors([{"kind": "stable_install", "repo": "o/r"}])) == 1
    assert len(post_merge_schema_errors([{"kind": "restart"}])) == 1


@pytest.mark.parametrize("description", ["", "   ", None, 4])
def test_post_merge_manual_check_without_usable_description(description):
    item = {"kind": "manual_check", "description": description}
    assert len(post_merge_schema_errors([item])) == 1


def test_post_merge_manual_check_without_description_key():
    assert len(post_merge_schema_errors([{"kind": "manual_check"}])) == 1


def test_post_merge_one_problem_per_bad_item():
    items = ["x", {"kind": "bogus"}, {"kind": "restart"}, VALID_POST_MERGE[1]]
    assert len(post_merge_schema_errors(items)) == 3


def _ac(yaml_text: str) -> str:
    return f"## {_sec('acceptance_criteria')}\n\n```yaml\n{yaml_text}\n```\n"


def test_ac_test_path_present():
    assert ac_contract_has_test_path(_ac("paths_must_exist:\n  - tests/test_a.py"))


def test_ac_test_path_absent_cases():
    assert not ac_contract_has_test_path("## Background\n\ntext\n")
    assert not ac_contract_has_test_path(f"## {_sec('acceptance_criteria')}\n\n- [ ] item\n")
    assert not ac_contract_has_test_path(_ac("other: 1"))
    assert not ac_contract_has_test_path(_ac("paths_must_exist: [unclosed"))
    assert not ac_contract_has_test_path(_ac("- tests/a.py"))
    assert not ac_contract_has_test_path(_ac("paths_must_exist: tests/a.py"))
    assert not ac_contract_has_test_path(_ac("paths_must_exist:\n  - src/a.py\n  - 5"))
