"""Tests for issuesmith.targets error reporting and well-formed bodies."""

from __future__ import annotations

from typing import Any, Callable

import pytest

from issuesmith.config import get_config
from issuesmith.errors import InvalidValueError, IssuesmithError
from issuesmith.targets import (
    AC_CONTRACT_HINT,
    AC_TARGETS_HINT,
    METADATA_PRIMARY_HINT,
    METADATA_TARGETS_HINT,
    Target,
    targets_from_issue,
)

ISSUE_REPO = "owner/host"


def _ac(yaml_text: str) -> Callable[[], str]:
    """Return a builder; the heading is read lazily so import never loads config."""

    def build() -> str:
        heading = get_config().sections["acceptance_criteria"]
        return f"## {heading}\n\n```yaml\n{yaml_text}```\n"

    return build


def _body(body: Any) -> str | None:
    return body() if callable(body) else body


CASES: list[tuple[str, dict[str, Any], Any, str, str]] = [
    ("meta-not-list", {"targets": "x"}, None,
     "metadata targets must be a list", METADATA_TARGETS_HINT),
    ("meta-empty", {"targets": []}, None,
     "metadata targets is empty", METADATA_TARGETS_HINT),
    ("meta-not-dict", {"targets": ["a/b"]}, None,
     "each metadata targets entry must be a dict", METADATA_TARGETS_HINT),
    ("meta-no-repo", {"targets": [{"allow_paths": ["x"]}]}, None,
     "each metadata targets entry needs a repo", METADATA_TARGETS_HINT),
    ("meta-zero-primary", {"targets": [{"repo": "a/b"}, {"repo": "c/d"}]}, None,
     "exactly one target must have primary=True (got 0)", METADATA_PRIMARY_HINT),
    ("meta-two-primary",
     {"targets": [{"repo": "a/b", "primary": True}, {"repo": "c/d", "primary": True}]},
     None, "exactly one target must have primary=True (got 2)", METADATA_PRIMARY_HINT),
    ("ac-not-list", {}, _ac("targets: x\n"),
     "acceptance criteria targets must be a list", AC_TARGETS_HINT),
    ("ac-not-dict", {}, _ac("targets:\n  - a/b\n"),
     "each acceptance criteria targets entry must be a dict", AC_TARGETS_HINT),
    ("ac-no-repo", {}, _ac("targets:\n  - contract: {}\n"),
     "each acceptance criteria targets entry needs a repo", AC_TARGETS_HINT),
    ("ac-contract-not-dict", {}, _ac("targets:\n  - repo: a/b\n    contract: x\n"),
     "contract must be a dict", AC_CONTRACT_HINT),
]
IDS = [c[0] for c in CASES]


@pytest.mark.parametrize(("meta", "body", "message", "hint"),
                         [c[1:] for c in CASES], ids=IDS)
def test_malformed_targets_raise_invalid_value(tmp_config, meta, body, message, hint):
    with pytest.raises(InvalidValueError) as info:
        targets_from_issue(meta, issue_repo=ISSUE_REPO, body=_body(body))
    exc = info.value
    assert isinstance(exc, IssuesmithError)
    assert isinstance(exc, ValueError)
    assert exc.code == "INVALID_VALUE"
    assert exc.hint == hint
    assert str(exc) == message


@pytest.mark.parametrize(("meta", "body"), [c[1:3] for c in CASES], ids=IDS)
def test_malformed_targets_caught_as_value_error(meta, body):
    caught = False
    try:
        targets_from_issue(meta, issue_repo=ISSUE_REPO, body=_body(body))
    except ValueError:
        caught = True
    assert caught


def test_metadata_targets_list_well_formed():
    meta = {
        "base_branch": "dev",
        "targets": [
            {"repo": "z/sec", "allow_paths": ["docs/a.md"]},
            {"repo": "a/main", "primary": True, "allow_paths": ["src/x.py"],
             "base": "release"},
        ],
    }
    assert targets_from_issue(meta, issue_repo=ISSUE_REPO) == [
        Target("a/main", "release", ("src/x.py",), {}, True),
        Target("z/sec", "dev", ("docs/a.md",), {}, False),
    ]


def test_ac_targets_contract_well_formed(tmp_config):
    body = _ac(
        "targets:\n"
        "  - repo: a/main\n"
        "    contract:\n"
        "      paths_must_exist: [src/x.py]\n"
    )
    meta = {"target_repo": "a/main", "allow_paths": ["src/x.py"]}
    assert targets_from_issue(meta, issue_repo=ISSUE_REPO, body=_body(body)) == [
        Target("a/main", "main", ("src/x.py",),
               {"paths_must_exist": ["src/x.py"]}, True),
    ]


def test_legacy_target_repo_and_host_allow_paths():
    meta = {
        "target_repo": "a/main",
        "allow_paths": ["src/x.py"],
        "host_allow_paths": ["docs/y.md"],
    }
    assert targets_from_issue(meta, issue_repo=ISSUE_REPO) == [
        Target("a/main", "main", ("src/x.py",), {}, True),
        Target(ISSUE_REPO, "main", ("docs/y.md",), {}, False),
    ]
