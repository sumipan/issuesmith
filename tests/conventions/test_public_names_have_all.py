"""Names imported across ``issuesmith`` modules must be public and listed in ``__all__``."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"


def _module_name(path: Path, src: Path) -> tuple[str, bool]:
    parts = list(path.relative_to(src).with_suffix("").parts)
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


def _literal_all(tree: ast.Module) -> list[str] | None:
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            value = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and node.value is not None
        ):
            value = node.value
        if value is not None:
            return list(ast.literal_eval(value))
    return None


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def scan(src: Path, package: str = "issuesmith") -> list[str]:
    """Return one message per violating import under ``src/<package>``."""
    pkg = src / package
    files = sorted(pkg.rglob("*.py"))
    modules: dict[str, tuple[Path, list[str] | None]] = {}
    trees: dict[Path, ast.Module] = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        trees[path] = tree
        modules[_module_name(path, src)[0]] = (path, _literal_all(tree))

    problems: list[str] = []
    for path in files:
        module, is_pkg = _module_name(path, src)
        rel = path.relative_to(src.parent) if src.parent in path.parents else path
        for node in ast.walk(trees[path]):
            if not isinstance(node, ast.ImportFrom):
                continue
            source = _resolve(node, module, is_pkg)
            if source != package and not source.startswith(package + "."):
                continue
            if source == module:
                continue
            exports = modules[source][1] if source in modules else None
            for alias in node.names:
                where = f"{rel}:{node.lineno} {source}.{alias.name}"
                if alias.name == "*":
                    problems.append(f"{where} star import")
                    continue
                if f"{source}.{alias.name}" in modules:
                    continue
                if alias.name.startswith("_") and not _is_dunder(alias.name):
                    problems.append(f"{where} private name")
                elif exports is not None and alias.name not in exports:
                    problems.append(f"{where} missing from __all__")
    return problems


def _all_lists(src: Path, package: str = "issuesmith") -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in sorted((src / package).rglob("*.py")):
        names = _literal_all(ast.parse(path.read_text(encoding="utf-8")))
        if names is not None:
            out[_module_name(path, src)[0]] = names
    return out


def test_cross_module_imports_use_public_names() -> None:
    problems = scan(SRC)
    assert not problems, "cross-module import violations:\n" + "\n".join(problems)


def test_no_private_names_in_all() -> None:
    bad = [
        f"{mod}.{n}"
        for mod, names in _all_lists(SRC).items()
        for n in names
        if n.startswith("_")
    ]
    assert not bad, "private names in __all__: " + ", ".join(bad)


def test_readme_public_api_rows_match_all() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    lists = _all_lists(SRC)
    for target in ("issuesmith.andon", "issuesmith.queue", "issuesmith.verbs"):
        m = re.search(rf"^\| `{re.escape(target)}` \| (.*) \|$", readme, re.MULTILINE)
        assert m, f"README row for {target}"
        listed = re.findall(r"`([^`]+)`", m.group(1))
        assert listed == sorted(lists[target]), target


def _sample(tmp_path: Path, files: dict[str, str]) -> Path:
    src = tmp_path / "src"
    pkg = src / "samplepkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for name, text in files.items():
        (pkg / name).write_text(text, encoding="utf-8")
    return src


def test_scan_reports_name_missing_from_all(tmp_path: Path) -> None:
    src = _sample(
        tmp_path,
        {
            "a.py": '__all__ = ["x"]\nx = 1\ny = 2\n',
            "b.py": "\nfrom samplepkg.a import y\n",
        },
    )
    (msg,) = scan(src, "samplepkg")
    assert "samplepkg/b.py:2 samplepkg.a.y missing from __all__" in msg


def test_scan_reports_private_name(tmp_path: Path) -> None:
    src = _sample(
        tmp_path,
        {
            "a.py": "_hidden = 1\n",
            "b.py": "def f():\n    from .a import _hidden\n    return _hidden\n",
        },
    )
    (msg,) = scan(src, "samplepkg")
    assert "samplepkg/b.py:2 samplepkg.a._hidden private name" in msg


def test_scan_reports_star_import(tmp_path: Path) -> None:
    src = _sample(
        tmp_path,
        {"a.py": "x = 1\n", "b.py": "\n\nfrom samplepkg.a import *\n"},
    )
    (msg,) = scan(src, "samplepkg")
    assert "samplepkg/b.py:3 samplepkg.a.* star import" in msg
