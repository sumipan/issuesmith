"""scope_coupling: repository root config references in deletion search."""

from __future__ import annotations

from issuesmith.gate_rules.scope_coupling import (
    _deletion_search_pathspecs,
    check_deletion_references,
)
from tests.gate_rules import test_scope_coupling as _base
from tests.gate_rules.test_scope_coupling import _body, _init_repo

_clear_config_cache = _base._clear_config_cache

_ROOT_PYPROJECT_REF_FILES = {
    "pyproject.toml": (
        "[tool.ruff.lint.per-file-ignores]\n"
        '"tools/skill/report/analyzer.py" = ["TID251"]\n'
    ),
    "tools/skill/report/analyzer.py": "x = 1\n",
}

_DELETE_ANALYZER_ROW = (
    "| sumipan/issuesmith | tools/skill/report/analyzer.py | delete | retire |"
)


def test_deletion_reference_in_root_pyproject_covered_by_allow_paths(tmp_path):
    """Ref: #5886 AC2."""
    root = _init_repo(tmp_path / "pyproj_cov", _ROOT_PYPROJECT_REF_FILES)
    allow = ["tools/skill/report/analyzer.py", "pyproject.toml"]
    body = _body(allow, rows=_DELETE_ANALYZER_ROW)
    assert check_deletion_references(body, allow, root) == []


def test_deletion_search_pathspecs_without_repo_path_unchanged():
    """Ref: #5886 AC5."""
    deleted = "tools/skill/report/analyzer.py"
    assert _deletion_search_pathspecs(deleted) == (
        "src",
        "tests",
        "scripts",
        "tools",
        "tools/skill/report",
    )
