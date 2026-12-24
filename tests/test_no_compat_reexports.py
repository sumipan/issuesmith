"""AST guard: contract names must not be imported via compat re-export modules."""

from __future__ import annotations

import ast
from pathlib import Path

_CONTRACT_VIA_WRONG_MODULE = frozenset(
    {
        "SUB_HEADER_RE",
        "change_paths_for_repo",
        "extract_change_table_rows",
        "first_section",
        "iter_sub_blocks",
        "normalize_path",
        "parse_frontmatter_fields",
        "parse_table_rows",
        "plan_dep_refs",
        "table_cell_spans",
        "validate_frontmatter",
    }
)
_WRONG_IMPORT_MODULES = frozenset(
    {
        "issuesmith.queue_triage",
        "issuesmith.gate_rules.milestone_subdesign_rules",
    }
)
_COMPAT_DEFS: dict[str, frozenset[str]] = {
    "src/issuesmith/pr_scope.py": frozenset({"_FIXTURE_EXCLUDE"}),
    "src/issuesmith/ac_contract.py": frozenset({"REPO_ROOT"}),
    "src/issuesmith/context_hook.py": frozenset({"_fetch_issue_body_from_gh"}),
    "src/issuesmith/engine.py": frozenset({"_is_rate_limited"}),
}
_ROOT = Path(__file__).resolve().parents[1]


def _py_files() -> list[Path]:
    roots = [_ROOT / "src" / "issuesmith", _ROOT / "tests"]
    return sorted(p for root in roots for p in root.rglob("*.py") if p.is_file())


def _module_level_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def test_no_compat_reexports_or_shims() -> None:
    violations: list[str] = []
    for path in _py_files():
        rel = path.relative_to(_ROOT).as_posix()
        if rel == "tests/test_no_compat_reexports.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in _WRONG_IMPORT_MODULES:
                for alias in node.names:
                    if alias.name in _CONTRACT_VIA_WRONG_MODULE:
                        violations.append(
                            f"{rel}:{node.lineno}: imports {alias.name} from {node.module}"
                        )
        forbidden = _COMPAT_DEFS.get(rel)
        if forbidden:
            found = forbidden & _module_level_names(tree)
            for name in sorted(found):
                violations.append(f"{rel}: defines compat name {name}")
    assert not violations, "compat import/shim violations:\n" + "\n".join(violations)
