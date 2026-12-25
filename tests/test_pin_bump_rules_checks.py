"""Behaviour tests for the ``pin_bump`` gate rules, through ``collect_violations``.

Not covered: the branch of ``PinBumpRules.check`` that filters packages by the
base ``pyproject.toml``. It needs a git clone of the target repository; here
``paths.external_dir`` is empty, so no git command runs.
"""

from __future__ import annotations

import pytest
import yaml

from issuesmith import env
from issuesmith.config import get_config, reset_config_cache
from issuesmith.step_verify import collect_violations

PREFIX = "pin_bump."
TARGET = "example/target"


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch):
    external = tmp_path / "external"
    external.mkdir()
    cfg = {
        "repo": "example/repo",
        "supported_repos": ["example/repo", TARGET],
        "pin_packages": ["libalpha", "target"],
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


def _table(*rows: tuple[str, str]) -> str:
    cols = get_config().language.change_table_columns
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += [f"| {TARGET} | {path} | {kind} | d |" for path, kind in rows]
    return "\n".join(lines)


def _body(
    *,
    allow_paths: list[str] | None = None,
    design_text: str = "Raise the libalpha pin to v1.2.3.",
    rows: tuple[tuple[str, str], ...] = (("pyproject.toml", "modify"), ("src/a.py", "modify")),
    extra_meta: dict | None = None,
) -> str:
    meta = {
        "target_repo": TARGET,
        "base_branch": "main",
        "allow_paths": allow_paths if allow_paths is not None else ["pyproject.toml", "src/a.py"],
        **(extra_meta or {}),
    }
    design = get_config().sections["design"]
    return (
        f"```yaml\n{yaml.safe_dump(meta)}```\n\n"
        f"## {design}\n\n{design_text}\n\n{_table(*rows)}\n"
    )


def _ids(body: str, labels: list[str] | None = None) -> set[str]:
    return {
        v.rule_id
        for v in collect_violations(body, labels or [])
        if v.rule_id.startswith(PREFIX)
    }


def test_pin_change_in_feature_issue_is_rejected():
    assert _ids(_body()) == {PREFIX + "in_feature_issue"}


def test_direct_reference_pin_is_rejected():
    body = _body(design_text="Use libalpha @ git+https://example.invalid/x@v2.0.0 here.")
    assert _ids(body) == {PREFIX + "in_feature_issue"}


def test_requires_pins_metadata_is_rejected():
    body = _body(extra_meta={"requires_pins": ["libalpha"]})
    assert _ids(body) == {PREFIX + "requires_pins_removed"}


def test_requires_pins_wins_even_with_bump_label():
    body = _body(extra_meta={"requires_pins": ["libalpha"]})
    assert _ids(body, ["bump:libalpha"]) == {PREFIX + "requires_pins_removed"}


def test_own_package_is_not_a_pin_bump():
    body = _body(design_text="Raise the target pin to v1.2.3.")
    assert _ids(body) == set()


def test_no_pyproject_in_metadata_or_table():
    body = _body(allow_paths=["src/a.py"], rows=(("src/a.py", "modify"),))
    assert _ids(body) == set()


def test_bump_label_exempts():
    assert _ids(_body(), ["bump:libalpha"]) == set()


def test_pin_only_table_exempts():
    body = _body(rows=(("pyproject.toml", "modify"), ("tests/test_a.py", "new")))
    assert _ids(body) == set()


def test_version_without_pin_wording_is_not_a_pin_change():
    body = _body(design_text="Ported from libalpha v1.2.3 behaviour.")
    assert _ids(body) == set()


def test_pin_wording_for_unlisted_package_is_ignored():
    body = _body(design_text="Raise the otherlib pin to v1.2.3.")
    assert _ids(body) == set()


def test_pyproject_only_in_table_with_allow_paths_lacking_it():
    body = _body(allow_paths=["src/a.py"])
    assert _ids(body) == set()


def test_body_without_metadata_block_is_ignored():
    assert _ids("## Design\n\nRaise the libalpha pin to v1.2.3.\n") == set()
