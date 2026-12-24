"""``resume`` refuses to continue a worktree whose recorded design no longer matches the issue."""
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

ISSUE = 7
BRANCH = "feat/design-changed"
STEPS = ("prepare", "implement", "verify")

_CONFIG = """\
repo: example/host
supported_repos: [example/host]
label_namespace: issuesmith
engines:
  implementation:
    heavy: [[cursor, auto]]
phases:
  - name: develop
    role: implementation
    entry_step: prepare
    handler: develop
    steps: [prepare, implement, verify]
steps:
  prepare: {module: issuesmith.lines.develop.prepare}
  implement: {module: issuesmith.lines.develop.implement}
  verify: {module: issuesmith.lines.develop.verify}
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class _Forge:
    def __init__(self, body: str) -> None:
        self.body = body

    def issue_get(self, number, fields=None):
        return {"number": number, "state": "OPEN", "labels": [], "body": self.body}

    def __getattr__(self, name):
        raise RuntimeError(f"forge.{name} is not faked")


class _Store:
    in_flight: list[dict] = []

    def snapshot(self):
        return SimpleNamespace(in_flight=list(self.in_flight))

    @contextmanager
    def dispatch_lock(self):
        yield

    def remove_in_flight(self, issue):
        type(self).in_flight = [e for e in self.in_flight if e["issue"] != issue]

    def add_in_flight(self, issue, engine, **fields):
        type(self).in_flight = [*self.in_flight, {"issue": issue, "engine": engine, **fields}]


@pytest.fixture
def line(tmp_path, monkeypatch):
    """Host root with config, a target repo with a bare remote, and a worktree made by prepare.run."""
    import issuesmith.resume as resume_mod
    from issuesmith.config import get_config, reset_config_cache
    from issuesmith.contract import StepContext
    from issuesmith.lines.develop import prepare

    (tmp_path / "issuesmith.yaml").write_text(_CONFIG)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    reset_config_cache()
    cfg = get_config()

    remote, repo, worktree = tmp_path / "remote.git", tmp_path / "repo", tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("x\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    monkeypatch.chdir(repo)

    s = cfg.sections
    body = (
        "```yaml\nbase_branch: main\nallow_paths:\n  - src/a.py\n```\n\n"
        f"## {s['background']}\n\nwhy\n\n"
        f"## {s['design']}\n\n- change a\n- change b\n\n"
        f"## {s['acceptance_criteria']}\n\n- [ ] a works\n- [ ] b works\n"
    )
    forge = _Forge(body)
    monkeypatch.setattr(prepare, "get_forge", lambda *a, **k: forge)
    monkeypatch.setattr(resume_mod, "get_forge", lambda *a, **k: forge)
    ctx = StepContext(
        issue_number=str(ISSUE),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="test",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch=BRANCH,
    )
    assert prepare.run(ctx, cfg.steps["prepare"]).status == "done"

    cfg.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with cfg.paths.exec_jsonl.open("w", encoding="utf-8") as fh:
        for i, step in enumerate(STEPS):
            rec = {
                "uuid": f"uuid-{step}",
                "idempotency_key": f"issuesmith:develop:{ISSUE}",
                "command": f"python3 -m issuesmith step {step} worktree_path={worktree}",
                "depends": [f"uuid-{STEPS[i - 1]}"] if i else [],
                "annotations": {"step_name": step},
            }
            fh.write(json.dumps(rec) + "\n")

    _Store.in_flight = [{"issue": ISSUE, "engine": "cursor", "phase": "develop"}]
    monkeypatch.setattr(resume_mod, "QueueStore", _Store)

    recovers: list[list[str]] = []
    real_run = subprocess.run

    def _run(cmd, *args, **kwargs):
        if list(cmd[1:5]) == ["-m", "ghdag", "dag", "recover"] and "--issue" in cmd:
            recovers.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _run)
    yield SimpleNamespace(cfg=cfg, forge=forge, worktree=worktree, recovers=recovers, sections=s)
    reset_config_cache()


def _resume():
    from issuesmith.resume import resume

    return resume(ISSUE, from_step="implement", force=True)


def test_design_edit_refuses_resume_without_side_effects(line, capsys):
    head = _git(line.worktree, "rev-parse", "HEAD")
    in_flight = list(_Store.in_flight)
    capsys.readouterr()
    line.forge.body = line.forge.body.replace("- change b", "- change c")

    assert _resume() == 1
    err_lines = capsys.readouterr().err.splitlines()
    assert len(err_lines) == 1
    assert "prepare" in err_lines[0] and str(line.worktree) in err_lines[0]
    assert _git(line.worktree, "rev-parse", "HEAD") == head
    assert _Store.in_flight == in_flight
    assert line.recovers == []


@pytest.mark.parametrize(
    "edit",
    [
        lambda b, s: b.replace("- [ ] a works", "- [x] a works"),
        lambda b, s: b.replace("- change a\n", "   - change a   \n\n\n"),
        lambda b, s: b.replace("why", "a different reason"),
        lambda b, s: b.replace("  - src/a.py", "  - src/a.py\n  - src/b.py"),
    ],
    ids=["ac_checkbox", "whitespace", "other_section", "yaml_block"],
)
def test_edits_outside_the_design_keep_the_record_and_resume(line, edit):
    from issuesmith.design_snapshot import compare_snapshot

    line.forge.body = edit(line.forge.body, line.sections)
    assert compare_snapshot(line.worktree, line.forge.body) == "match"
    assert _resume() == 0
    assert len(line.recovers) == 1


def test_worktree_without_record_resumes_as_before(line):
    from issuesmith.design_snapshot import snapshot_path

    snapshot_path(line.worktree).unlink()
    line.forge.body = line.forge.body.replace("- change b", "- change c")
    assert _resume() == 0
    assert len(line.recovers) == 1


def test_malformed_record_refuses_resume(line):
    from issuesmith.design_snapshot import snapshot_path

    snapshot_path(line.worktree).write_text("{not json", encoding="utf-8")
    assert _resume() == 1
    assert line.recovers == []
