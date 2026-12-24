import tomllib


def test_mypy_overrides_target_existing_issuesmith_modules(pytestconfig):
    data = tomllib.loads((pytestconfig.rootpath / "pyproject.toml").read_text(encoding="utf-8"))
    missing = []
    for override in data["tool"]["mypy"].get("overrides", []):
        mod = override.get("module", [])
        names = [mod] if isinstance(mod, str) else mod
        for name in names:
            if not name.startswith("issuesmith."):
                continue
            stem = name.removesuffix(".*")
            path = pytestconfig.rootpath / "src" / stem.replace(".", "/")
            if not path.with_suffix(".py").is_file() and not (path / "__init__.py").is_file():
                missing.append(name)
    assert not missing, f"mypy overrides name missing modules: {', '.join(missing)}"
