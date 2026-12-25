"""Tests for the helpers shared by the develop step modules."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

from issuesmith.config import StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import _shared, merge, prepare
from issuesmith.verbs.worktree import WorktreeError

DEVELOP_DIR = Path(_shared.__file__).parent
STEP_MODULES = ["merge", "prepare", "publish", "pin", "design", "split"]


def _ctx(**kw: str) -> StepContext:
    base = dict(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path="",
        source="t",
        workflow_name="w",
    )
    base.update(kw)
    return StepContext(**base)  # type: ignore[arg-type]


def _edit_config(path: Path, **updates: object) -> None:
    data = yaml.safe_load(path.read_text()) or {}
    for key, value in updates.items():
        if key == "external_dir":
            data.setdefault("paths", {})["external_dir"] = value
        else:
            data[key] = value
    path.write_text(yaml.safe_dump(data))
    reset_config_cache()


def test_abs_under_config(tmp_config: Path, tmp_path: Path) -> None:
    absolute = tmp_path / "x" / "y"
    assert _shared.abs_under_config(absolute) == absolute
    assert _shared.abs_under_config(Path("a/b")) == get_config().root / "a/b"


@pytest.mark.parametrize(
    ("host", "flag", "expected"),
    [
        (False, "true", True),
        (False, "false", True),
        (True, "true", True),
        (True, "false", False),
    ],
)
def test_cross_repo(tmp_config: Path, host: bool, flag: str, expected: bool) -> None:
    _edit_config(tmp_config, host_is_repo_checkout=host)
    assert _shared.cross_repo(_ctx(is_cross_repo=flag)) is expected


def test_target_clone(tmp_config: Path, tmp_path: Path) -> None:
    err = RuntimeError("no clone here")
    absolute = tmp_path / "clone"
    assert _shared.target_clone(_ctx(target_clone_path=str(absolute)), err) == absolute
    assert (
        _shared.target_clone(_ctx(target_clone_path="rel/clone"), err)
        == get_config().root / "rel/clone"
    )
    _edit_config(tmp_config, external_dir="ext")
    got = _shared.target_clone(_ctx(target_repo="owner/name"), err)
    assert got == _shared.abs_under_config(Path(get_config().paths.external_dir) / "name")
    with pytest.raises(RuntimeError, match="no clone here"):
        _shared.target_clone(_ctx(), err)


def test_caller_errors(tmp_config: Path) -> None:
    with pytest.raises(
        RuntimeError, match="target_clone_path is missing for cross-repo merge cleanup"
    ):
        merge._target_clone(_ctx())
    with pytest.raises(
        WorktreeError, match="target_clone_path is missing for cross-repo prepare"
    ):
        prepare._target_clone(_ctx())


def test_resolve_step_id(tmp_config: Path) -> None:
    assert _shared.resolve_step_id(get_config().steps["design"]) == "design"
    assert _shared.resolve_step_id(StepConfig()) is None


def test_worktree_path(tmp_config: Path, tmp_path: Path) -> None:
    absolute = tmp_path / "wt"
    assert _shared.worktree_path(_ctx(worktree_path=f"  {absolute}  ")) == absolute
    assert _shared.worktree_path(_ctx(worktree_path=" wt/x ")) == get_config().root / "wt/x"


def _top_level_functions(name: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((DEVELOP_DIR / f"{name}.py").read_text())
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


@pytest.mark.parametrize("name", STEP_MODULES)
def test_no_local_copies(name: str) -> None:
    funcs = _top_level_functions(name)
    for banned in ("_abs_under_config", "_cross_repo", "_resolve_step_id", "_worktree", "_worktree_path"):
        assert banned not in funcs


@pytest.mark.parametrize("name", ["merge", "prepare"])
def test_target_clone_is_wrapper(name: str) -> None:
    fn = _top_level_functions(name)["_target_clone"]
    assert len(fn.body) == 1
    stmt = fn.body[0]
    assert isinstance(stmt, ast.Return)
    call = stmt.value
    assert isinstance(call, ast.Call)
    assert isinstance(call.func, ast.Name) and call.func.id == "target_clone"
