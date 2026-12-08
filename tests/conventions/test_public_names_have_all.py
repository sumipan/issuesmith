"""__all__ names resolve; cross-module imports must not use private (``_``) names."""
from __future__ import annotations

import importlib

import pytest

from tests.conventions._util import SRC, import_froms, module_name, py_files


def _modules_with_all() -> list[str]:
    return [module_name(p) for p in py_files(SRC) if "__all__" in p.read_text(encoding="utf-8")]


@pytest.mark.parametrize("modname", _modules_with_all())
def test_all_names_resolve(modname: str):
    mod = importlib.import_module(modname)
    for name in getattr(mod, "__all__", ()):
        assert hasattr(mod, name), f"{modname}.__all__ names missing attribute {name}"


def _found_private_imports() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in py_files(SRC):
        this = module_name(path)
        for module, name, _ in import_froms(path):
            if not name.startswith("_") or name.startswith("__") or module == this:
                continue
            found.add((module, name))
    return found


def test_no_private_cross_module_imports():
    found = _found_private_imports()
    assert not found, (
        f"private cross-module imports (use a public name): {sorted(found)}"
    )
