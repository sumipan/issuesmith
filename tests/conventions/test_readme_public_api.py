"""Convention: each README Public API row is a sorted, duplicate-free subset of ``__all__``."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "issuesmith"
MODULES = {
    "issuesmith.andon": PKG / "andon.py",
    "issuesmith.config": PKG / "config.py",
    "issuesmith.contract": PKG / "contract.py",
    "issuesmith.forge": PKG / "forge.py",
    "issuesmith.gates": PKG / "gates" / "__init__.py",
    "issuesmith.queue": PKG / "queue.py",
    "issuesmith.verbs": PKG / "verbs" / "__init__.py",
}


def _literal_all(path: Path) -> list[str]:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return list(ast.literal_eval(node.value))
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and node.value is not None
        ):
            return list(ast.literal_eval(node.value))
    raise AssertionError(f"no __all__ in {path}")


def readme_row_problems(readme: str, exports: dict[str, list[str]]) -> list[str]:
    problems: list[str] = []
    for module, allowed in exports.items():
        m = re.search(rf"^\| `{re.escape(module)}` \| (.*) \|$", readme, re.MULTILINE)
        if not m:
            problems.append(f"{module}: no README row")
            continue
        listed = re.findall(r"`([^`]+)`", m.group(1))
        for name in listed:
            if name not in allowed:
                problems.append(f"{module}: {name} is not in __all__")
        for name in sorted({n for n in listed if listed.count(n) > 1}):
            problems.append(f"{module}: {name} is repeated")
        if listed != sorted(listed):
            problems.append(f"{module}: row is not sorted")
    return problems


def test_readme_public_api_rows_are_subset_of_all() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    exports = {m: _literal_all(p) for m, p in MODULES.items()}
    assert readme_row_problems(readme, exports) == []


def _readme(row: str) -> str:
    return f"| Module | Symbols |\n|---|---|\n| `m.a` | {row} |\n"


EXPORTS = {"m.a": ["Alpha", "Beta", "gamma"]}


def test_sample_name_not_in_all_is_a_problem() -> None:
    assert readme_row_problems(_readme("`Alpha`, `Zed`"), EXPORTS) == [
        "m.a: Zed is not in __all__"
    ]


def test_sample_row_with_fewer_names_is_fine() -> None:
    assert readme_row_problems(_readme("`Alpha`, `gamma`"), EXPORTS) == []


def test_sample_unsorted_row_is_a_problem() -> None:
    assert readme_row_problems(_readme("`gamma`, `Alpha`"), EXPORTS) == [
        "m.a: row is not sorted"
    ]


def test_sample_repeated_name_is_a_problem() -> None:
    problems = readme_row_problems(_readme("`Alpha`, `Alpha`"), EXPORTS)
    assert "m.a: Alpha is repeated" in problems


def test_sample_missing_row_is_a_problem() -> None:
    assert readme_row_problems("", EXPORTS) == ["m.a: no README row"]
