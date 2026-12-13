"""Develop line split step — milestone child creation (Refs #9451)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
import yaml

import issuesmith.config as config_module
from issuesmith.config import StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.engine import OrderRun
from issuesmith.forge_guard import guard_step_forge
from issuesmith.language import EN
from issuesmith.lines.develop import split as develop_split
from issuesmith.queue_store import QueueStore

_REPO = "sumipan/issuesmith"


def _write_split_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    milestone_label: str = "scope:milestone",
    label_write_guard: str = "warn",
) -> None:
    templates = tmp_path / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "sub-body.md").write_text(
        "${issue_number} ${row_number} ${row_title} ${child_body_file} ${execution_constraints}\n",
        encoding="utf-8",
    )
    data = {
        "repo": "example/host",
        "label_namespace": "issuesmith",
        "milestone_label": milestone_label,
        "label_write_guard": label_write_guard,
        "supported_repos": [_REPO, "example/host"],
        "paths": {"template_dir": str(templates)},
        "phases": [
            {
                "name": "design",
                "role": "design",
                "entry_step": "split",
                "handler": "design",
                "steps": ["split"],
                "writes_files": False,
                "advance_when": ["deps_terminal"],
            },
        ],
        "steps": {
            "split": {
                "module": "issuesmith.lines.develop.split",
                "template": "sub-body.md",
            },
        },
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.setattr(config_module, "EN", EN)
    monkeypatch.chdir(tmp_path)
    reset_config_cache()


@pytest.fixture
def split_client(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _write_split_config(tmp_path, monkeypatch)
    from ghdag.forge import get_forge

    client = get_forge()
    for _ in range(100):
        client.issue_create("seed", "seed body")
    yield client
    reset_config_cache()


def _split_ctx(**overrides: str) -> StepContext:
    base = {
        "issue_number": "1",
        "base_branch": "main",
        "handler_name": "design",
        "is_cross_repo": "false",
        "target_clone_path": "",
        "source": "test",
        "workflow_name": "issuesmith",
        "worktree_path": str(Path.cwd()),
        "execution_constraints": "batch",
        "target_repo": _REPO,
    }
    base.update(overrides)
    return StepContext(**base)


def _parent_body(
    *,
    row2_dep: str | None = None,
    row3: bool = False,
    row3_dep: str | None = None,
    row1_dep: str | None = None,
    row3_path: str = "src/c.py",
) -> str:
    lang = EN
    s = lang.sections
    scope, policy, files, ac = lang.sub_design_subsections
    repo_col, path_col, kind_col, note_col = lang.change_table_columns
    dep2 = row2_dep if row2_dep is not None else "#1"
    dep1 = row1_dep if row1_dep is not None else lang.no_deps_word

    def sub(num: int, path: str) -> str:
        return (
            f"#### {lang.sub_header_prefix}{num}: part {num}\n\n"
            f"**{scope}**: work {num}\n\n"
            f"**{policy}**: approach {num}\n\n"
            f"**{files}**:\n"
            f"| {repo_col} | {path_col} | {kind_col} | {note_col} |\n"
            "|---|---|---|---|\n"
            f"| `{_REPO}` | `{path}` | modify | x |\n\n"
            f"**{ac}**:\n- [ ] done {num}\n\n"
        )

    plan_rows = [
        f"| 1 | first | `{_REPO}` | a | {dep1} |",
        f"| 2 | second | `{_REPO}` | b | {dep2} |",
    ]
    subs = sub(1, "src/a.py") + sub(2, "src/b.py")
    if row3:
        dep3 = row3_dep if row3_dep is not None else lang.no_deps_word
        plan_rows.append(f"| 3 | third | `{_REPO}` | c | {dep3} |")
        subs += sub(3, row3_path)

    return (
        f"```yaml\ntarget_repo: {_REPO}\nbase_branch: main\n```\n\n"
        f"## {s['design']}\n\nParent.\n\n"
        f"{subs}"
        f"## {s['acceptance_criteria']}\n\n- [ ] ok\n\n"
        f"## {s['milestone']}\n\n### {s['sub_plan']}\n\n"
        f"{lang.sub_plan_header}\n|---|---|---|---|---|\n"
        + "\n".join(plan_rows)
        + "\n"
    )


def _create_parent(client, body: str, *, labels: list[str] | None = None) -> int:
    if labels is None:
        labels = ["scope:milestone", "issuesmith:design-done"]
    return int(client.issue_create("parent", body, labels=labels))


def _split_step() -> StepConfig:
    return get_config().steps["split"]


def test_split_creates_children_in_dependency_order(split_client) -> None:
    """Refs #9451 AC-1 — row 2 depending on row 1 links both children to the parent."""
    parent = _create_parent(split_client, _parent_body(row2_dep="#1"))
    result = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
    )
    assert result.status == "done"
    children = split_client.list_sub_issues(parent)
    assert len(children) == 2
    nums = sorted(c["number"] for c in children)
    second = split_client.issue_get(nums[1], fields=["body"])
    assert f"#{nums[0]}" in str(second.get("body") or "")


def test_split_creates_dependee_first_when_row1_depends_on_row2(split_client) -> None:
    """Refs #9451 AC-2 — inverted plan order still creates the dependee first."""
    parent = _create_parent(
        split_client,
        _parent_body(row1_dep="#2", row2_dep=EN.no_deps_word),
    )
    result = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
    )
    assert result.status == "done"
    by_title = {c["title"]: c["number"] for c in split_client.list_sub_issues(parent)}
    first_num = by_title["first"]
    second_num = by_title["second"]
    assert second_num < first_num
    body_first = str(split_client.issue_get(first_num, fields=["body"]).get("body") or "")
    assert f"#{second_num}" in body_first


def test_split_children_failed_then_resume_keeps_first_child(split_client, tmp_path) -> None:
    """Refs #9451 AC-3 — failed validation skips dependents; resume finishes without recreating."""
    parent = _create_parent(
        split_client,
        _parent_body(row3=True, row2_dep=EN.no_deps_word, row3_dep="#2"),
    )
    polish_state = {"first_pass": True}

    def fake_order_runner(_role, order, *, cwd=None, template=None):
        if not polish_state["first_pass"]:
            return OrderRun(0, "", ())
        parts = order.strip().split()
        if len(parts) >= 4 and parts[1] == "2":
            body_path = Path(parts[3])
            text = body_path.read_text(encoding="utf-8")
            stamped = (
                f"| `{_REPO}` | `src/b.py` | modify | x |\n"
                f"| `{_REPO}` | `tools/outside.py` | modify | x |\n"
            )
            if "`src/b.py`" in text:
                text = text.replace(
                    f"| `{_REPO}` | `src/b.py` | modify | x |\n",
                    stamped,
                )
                body_path.write_text(text, encoding="utf-8")
        return OrderRun(0, "", ())

    result1 = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=fake_order_runner,
    )
    assert result1.status == "andon"
    assert result1.andon is not None
    assert result1.andon.rule_id == "split.children_failed"
    children1 = split_client.list_sub_issues(parent)
    assert len(children1) == 1
    first_num = children1[0]["number"]

    polish_state["first_pass"] = False
    result2 = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
    )
    assert result2.status == "done"
    children2 = split_client.list_sub_issues(parent)
    assert len(children2) == 3
    assert any(c["number"] == first_num for c in children2)


def test_split_plan_invalid_on_cyclic_dependencies(split_client) -> None:
    """Refs #9451 AC-4 — cycles stop before creating any child."""
    parent = _create_parent(
        split_client,
        _parent_body(row1_dep="#2", row2_dep="#1"),
    )
    result = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "split.plan_invalid"
    assert split_client.list_sub_issues(parent) == []


def test_split_records_design_done_under_label_guard(split_client, monkeypatch, tmp_path) -> None:
    """Refs #9451 AC-5 — design-done projection works with label_write_guard enforce."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _write_split_config(
        tmp_path,
        monkeypatch,
        milestone_label="scope:milestone",
        label_write_guard="enforce",
    )
    from ghdag.forge import get_forge

    client = get_forge()
    for _ in range(100):
        client.issue_create("seed", "body")
    parent = int(
        client.issue_create(
            "parent",
            _parent_body(row2_dep=EN.no_deps_word),
            labels=["scope:milestone", "scope:migration"],
        )
    )
    with guard_step_forge("split", "enforce"):
        result = develop_split.run(
            _split_ctx(issue_number=str(parent)),
            _split_step(),
            order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
        )
    assert result.status == "done"
    child = client.list_sub_issues(parent)[0]
    labels = {
        item["name"] if isinstance(item, dict) else item
        for item in child.get("labels", [])
    }
    assert labels == {"issuesmith:design-done", "scope:migration"}
    assert QueueStore().issue_phases(child["number"]) == {"design": "done"}


def test_split_not_milestone_without_label(split_client) -> None:
    """Refs #9451 AC-6 — missing milestone label stops with split.not_milestone."""
    parent = _create_parent(
        split_client,
        _parent_body(row2_dep=EN.no_deps_word),
        labels=["issuesmith:design-done"],
    )
    result = develop_split.run(
        _split_ctx(issue_number=str(parent)),
        _split_step(),
        order_runner=lambda *_a, **_k: OrderRun(0, "", ()),
    )
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "split.not_milestone"
    assert split_client.list_sub_issues(parent) == []
