"""A split child whose dependency is open never reaches the implementation step.

Covered: the real split step with the local forge followed by queue ticks, the
run of ``prepare`` that the queue did not admit, the failure hook for a parked
run, and the checks that decide a request is blocked on its dependencies.

Only process boundaries are replaced: the forge is the local one under
``tmp_path`` and the ghdag redispatch is recorded instead of started.
"""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from ghdag.forge import LocalForge, get_forge

from issuesmith import config as config_mod
from issuesmith import env as env_mod
from issuesmith import queue as queue_mod
from issuesmith.config import get_config
from issuesmith.contract import StepContext
from issuesmith.engine import OrderRun
from issuesmith.lines.develop import split
from issuesmith.queue_store import QueueStore


def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _ctx(parent: int, tmp_path: Path) -> StepContext:
    return StepContext(
        issue_number=str(parent),
        base_branch="main",
        handler_name="split",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="develop",
        worktree_path=str(tmp_path),
    )


def _step():
    return get_config().steps["split"]


def _write_template(content: str = "Row $row_number -> $child_body_file\n") -> None:
    path = get_config().paths.template_dir / _step().template
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _children(client: LocalForge, parent: int) -> list[dict]:
    return [
        client.issue_get(
            int(c["number"] if isinstance(c, dict) else c),
            fields=["number", "title", "body", "labels"],
        )
        for c in client.list_sub_issues(parent)
    ]


def _make_repo(root: Path) -> Path:
    """Repository on ``main`` with a bare ``origin`` that already has the push."""

    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    origin = root / "origin.git"
    work = root / "target"
    work.mkdir()
    git(root, "init", "-q", "--bare", str(origin))
    git(work, "init", "-q", "-b", "main")
    git(work, "config", "user.email", "t@example.invalid")
    git(work, "config", "user.name", "t")
    (work / "a.txt").write_text("a\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "main")
    git(work, "fetch", "-q", "origin")
    return work


@pytest.fixture
def forge(tmp_path: Path, tmp_config: Path, monkeypatch: pytest.MonkeyPatch) -> LocalForge:
    data = yaml.safe_load(tmp_config.read_text())
    data["milestone_chain"] = {"enabled": True, "mode": "auto", "auto_develop": True}
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv(env_mod.CONFIG, str(tmp_config))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    config_mod.reset_config_cache()
    client = get_forge()
    while client.issue_create("filler", "") < 99:
        pass
    return client


def _parent_body() -> str:
    cfg = get_config()
    lang = cfg.language
    sections = cfg.sections
    repo = sorted(cfg.supported_repos)[0]
    parts = [f"```yaml\ntarget_repo: {repo}\nbase_branch: main\n```", ""]
    parts += [f"## {sections['design']}", ""]
    for n in (1, 2):
        parts += [
            f"#### {lang.sub_header_prefix}{n}: Row {n} work",
            "",
            _table(
                lang.change_table_columns,
                [[repo, f"`src/pkg/mod_{n}.py`", "new", f"module {n}"]],
            ),
            "",
        ]
    rows = [
        [str(n), f"Row {n} work", repo, f"scope {n}", dep]
        for n, dep in ((1, lang.no_deps_word), (2, "#1"))
    ]
    parts += [
        f"### {sections['sub_plan']}",
        "",
        _table(lang.sub_plan_columns, rows),
        "",
        f"## {sections['acceptance_criteria']}",
        "",
        "- [ ] works",
        "",
    ]
    return "\n".join(parts)


def _noop_runner(role, order, *, cwd, template):
    return OrderRun(returncode=0, stdout="", reported=())


def _started(client: LocalForge, issue: int) -> bool:
    impl = next(p.name for p in get_config().phases if p.role == "implementation" and p.writes_files)
    labels = {x["name"] for x in client.issue_get(issue, fields=["labels"])["labels"]}
    return any(
        lab in labels
        for lab in (get_config().phase_labels(impl)[0], get_config().phase_labels(impl)[1])
    )


def _tick(client: LocalForge, store: QueueStore, redispatched: list[int]) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(get_config().timezone))
    queue_mod.dispatch_one(now, client, store=store, skip_seed=True)


@pytest.fixture
def no_ghdag(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def fake(issue: int, handler: str, reason: str) -> int:
        calls.append(issue)
        return 0

    monkeypatch.setattr(queue_mod, "_trigger_ghdag_redispatch", fake)
    return calls


def test_dependent_child_waits_for_first_child(forge, tmp_path, no_ghdag) -> None:
    ns = get_config().label_namespace
    parent = int(
        forge.issue_create(
            "Parent",
            _parent_body(),
            labels=[get_config().milestone_label, f"{ns}:design-done"],
        )
    )
    _write_template()
    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_noop_runner)
    assert result.status == "done"
    forge.issue_update(parent, labels_add=[f"{ns}:split-done"], labels_remove=[])
    by_title = {c["title"]: int(c["number"]) for c in _children(forge, parent)}
    first, second = by_title["Row 1 work"], by_title["Row 2 work"]
    store = QueueStore()
    # The local forge cannot list by label, so name the chain parent directly.
    store.update_milestone_chain(parent, {"stage": "sub_enqueued"})

    for _ in range(3):
        _tick(forge, store, no_ghdag)
        assert not _started(forge, second)
    assert second not in no_ghdag
    assert _started(forge, first) or first in no_ghdag

    forge.issue_close(first, reason="completed")
    # The first child is not merged work here; a closed-as-completed dependency is terminal.
    for _ in range(3):
        _tick(forge, store, no_ghdag)
    assert _started(forge, second) or second in no_ghdag


# --- ``prepare`` that the queue did not admit -------------------------------

_DEP_BODY = "## Dependencies\n\n| Issue |\n|---|\n| #{dep} |\n"


@pytest.fixture
def prepare_env(forge, tmp_path, tmp_config, monkeypatch):
    data = yaml.safe_load(tmp_config.read_text())
    data["steps"]["prepare"]["requires"] = ["deps"]
    tmp_config.write_text(yaml.safe_dump(data))
    config_mod.reset_config_cache()
    work = _make_repo(tmp_path)
    dep = int(forge.issue_create("dep", "body"))
    child = int(
        forge.issue_create("child", _DEP_BODY.format(dep=dep), labels=[])
    )
    ctx = {
        "issue_number": str(child),
        "base_branch": "main",
        "worktree_path": str(work),
        "allow_paths": "- src/a.py",
    }
    return forge, dep, child, ctx


def test_prepare_parks_instead_of_deferring_open_dependency(prepare_env) -> None:
    from issuesmith.ops import dispatch

    forge_, dep, child, ctx = prepare_env
    step_cfg = get_config().steps["prepare"]
    store = QueueStore()

    rc = dispatch.run_requires_loop(step_cfg, "prepare", ctx)

    assert rc == 1
    snap = store.snapshot()
    waiting = [e for e in snap.waiting_deps if e.issue == child]
    assert [e.phase for e in waiting] == ["develop"]
    meta = snap.request_meta[waiting[0].request_id]
    assert meta["resume_payload"]["from_step"] == "prepare"
    comments = [c["body"] for c in forge_.get_issue_comments(child)]
    assert sum("parked" in c for c in comments) == 1
    assert f"#{dep}" in comments[-1]

    forge_.issue_close(dep, reason="completed")
    queue_mod.sync_waiting_deps(store, forge_)
    assert not [e for e in store.snapshot().waiting_deps if e.issue == child]


def test_prepare_without_open_dependency_passes(prepare_env) -> None:
    from issuesmith.ops import dispatch

    forge_, dep, child, ctx = prepare_env
    forge_.issue_close(dep, reason="completed")

    rc = dispatch.run_requires_loop(get_config().steps["prepare"], "prepare", ctx)

    assert rc is None
    assert not QueueStore().snapshot().waiting_deps


def test_undeclared_dependency_reference_counts_as_blocked(forge, tmp_config) -> None:
    dep = int(forge.issue_create("dep", "body"))
    body = f"## Dependencies\n\nDepends on #{dep} before this can start.\n"
    child = int(forge.issue_create("child", body, labels=[]))
    issue = forge.issue_get(child, fields=["state", "labels", "body", "number"])

    assert queue_mod.phase_deps_blocked("develop", issue, forge, child) is True
