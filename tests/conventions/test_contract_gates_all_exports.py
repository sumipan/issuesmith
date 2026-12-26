"""Names imported from ``issuesmith.contract`` / ``issuesmith.gates`` must be in ``__all__``."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
PKG = SRC / "issuesmith"
TARGETS = {
    "issuesmith.contract": PKG / "contract.py",
    "issuesmith.gates": PKG / "gates" / "__init__.py",
}


def _all_of(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return list(ast.literal_eval(node.value))
    raise AssertionError(f"no __all__ in {path}")


def _module_name(path: Path) -> tuple[str, bool]:
    rel = path.relative_to(SRC).with_suffix("")
    parts = list(rel.parts)
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    return ".".join(parts), is_pkg


def _resolve(node: ast.ImportFrom, module: str, is_pkg: bool) -> str:
    if node.level == 0:
        return node.module or ""
    base = module.split(".")
    if not is_pkg:
        base = base[:-1]
    base = base[: len(base) - (node.level - 1)]
    if node.module:
        base.append(node.module)
    return ".".join(base)


def _is_submodule(target: str, name: str) -> bool:
    d = TARGETS[target].parent
    return target == "issuesmith.gates" and (
        (d / f"{name}.py").exists() or (d / name / "__init__.py").exists()
    )


def test_imports_from_contract_and_gates_are_in_all() -> None:
    exports = {t: set(_all_of(p)) for t, p in TARGETS.items()}
    missing: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        if path in TARGETS.values():
            continue
        module, is_pkg = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            target = _resolve(node, module, is_pkg)
            if target not in TARGETS:
                continue
            for alias in node.names:
                if alias.name in exports[target] or _is_submodule(target, alias.name):
                    continue
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {target}.{alias.name}")
    assert not missing, "names missing from __all__:\n" + "\n".join(missing)


def test_all_excludes_internal_names() -> None:
    for target, path in TARGETS.items():
        names = _all_of(path)
        assert len(names) == len(set(names)), target
        for banned in ("PLAN_DEP_REF_RE", "SUB_HEADER_RE"):
            assert banned not in names, f"{target}.{banned}"
        assert not [n for n in names if n.startswith("_")], target


def test_readme_public_api_rows_match_all() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for target, path in TARGETS.items():
        m = re.search(rf"^\| `{re.escape(target)}` \| (.*) \|$", readme, re.MULTILINE)
        assert m, f"README row for {target}"
        listed = re.findall(r"`([^`]+)`", m.group(1))
        assert sorted(listed) == sorted(_all_of(path)), target
        assert listed == sorted(listed), f"{target} row is not sorted"
