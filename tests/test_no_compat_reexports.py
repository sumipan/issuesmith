import ast
from pathlib import Path

from issuesmith import contract as contract_mod


def test_no_compat_reexports_or_shims() -> None:
    root = Path(__file__).resolve().parents[1]
    wrong = frozenset({"issuesmith.queue_decision", "issuesmith.gate_rules.milestone_subdesign_rules"})
    extra = "sub_header_re normalize_path parse_frontmatter_fields plan_dep_refs table_cell_spans validate_frontmatter"
    contract = {n for n in contract_mod.CONTRACT_EXTRACTORS if not n.startswith("_")} | frozenset(extra.split())
    shims = {"src/issuesmith/pr_scope.py": "_FIXTURE_EXCLUDE", "src/issuesmith/ac_contract.py": "REPO_ROOT", "src/issuesmith/context_hook.py": "_fetch_issue_body_from_gh", "src/issuesmith/engine.py": "_is_rate_limited", "src/issuesmith/andon.py": "Andon"}
    violations: list[str] = []
    for scan in (root / "src" / "issuesmith", root / "tests"):
        for path in sorted(scan.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if rel == "tests/test_no_compat_reexports.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in wrong:
                    violations += [f"{rel}:{node.lineno}: {a.name} from {node.module}" for a in node.names if a.name in contract]
            if shim := shims.get(rel):
                defs = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
                assigns = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
                if shim in defs | assigns:
                    violations.append(f"{rel}: compat name {shim}")
    assert not violations, "\n".join(violations)
