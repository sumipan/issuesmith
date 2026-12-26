import re
import tomllib

_BOUND = re.compile(r"([A-Za-z0-9._-]+)>=([0-9][0-9A-Za-z.]*)")


def _dependencies(pytestconfig):
    path = pytestconfig.rootpath / "pyproject.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return data["project"]["dependencies"]


def test_every_runtime_dependency_has_a_lower_bound(pytestconfig):
    deps = _dependencies(pytestconfig)
    assert deps, "project.dependencies is empty"
    bad = [d for d in deps if not _BOUND.fullmatch(d)]
    assert not bad, f"dependencies not of the form name>=version: {bad}"


def test_readme_dependencies_row_lists_the_same_entries(pytestconfig):
    deps = _dependencies(pytestconfig)
    readme = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    rows = [ln for ln in readme.splitlines() if ln.startswith("| Dependencies |")]
    assert len(rows) == 1, "README needs exactly one Dependencies row"
    listed = re.findall(r"`([^`]+)`", rows[0])
    assert listed == deps
