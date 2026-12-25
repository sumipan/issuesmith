"""``resume`` refuses to continue a worktree whose recorded design no longer matches the issue."""
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

ISSUE = 7
BRANCH = "feat/design-changed"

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
    entry_step: {prepare}
    handler: develop
    steps: [{prepare}, implement, verify]
steps:
  {prepare}: {{module: issuesmith.lines.develop.prepare}}
  implement: {{module: issuesmith.lines.develop.implement}}
  verify: {{module: issuesmith.lines.develop.verify}}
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
def line(tmp_path, monkeypatch, request):
    """Host root with config, a target repo with a bare remote, and a worktree made by prepare.run."""
    from issuesmith.config import get_config, reset_config_cache

    prepare_step = getattr(request, "param", "prepare")
    steps = (prepare_step, "implement", "verify")
    (tmp_path / "issuesmith.yaml").write_text(_CONFIG.format(prepare=prepare_step))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    reset_config_cache()
    cfg = get_config()

    import issuesmith.resume as resume_mod
    from issuesmith.contract import StepContext
    from issuesmith.lines.develop import prepare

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
    assert prepare.run(ctx, cfg.steps[prepare_step]).status == "done"

    cfg.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with cfg.paths.exec_jsonl.open("w", encoding="utf-8") as fh:
        for i, step in enumerate(steps):
            rec = {
                "uuid": f"uuid-{step}",
                "idempotency_key": f"issuesmith:develop:{ISSUE}",
                "command": f"python3 -m issuesmith step {step} worktree_path={worktree}",
                "depends": [f"uuid-{steps[i - 1]}"] if i else [],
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
    yield SimpleNamespace(
        cfg=cfg,
        forge=forge,
        worktree=worktree,
        repo=repo,
        remote=remote,
        recovers=recovers,
        sections=s,
        ctx=ctx,
        prepare=prepare,
        prepare_step=prepare_step,
        tmp_path=tmp_path,
    )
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
    assert len(err_lines) == 2
    assert err_lines[0].startswith("error[") and err_lines[1].startswith("hint:")
    assert "prepare" in err_lines[1] and str(line.worktree) in err_lines[1]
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


def _ref_exists(git_dir: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(git_dir), "rev-parse", "--verify", "--quiet", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def _push_branch(line) -> None:
    (line.worktree / "work.txt").write_text("work\n")
    _git(line.worktree, "add", "work.txt")
    _git(line.worktree, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "work")
    _git(line.worktree, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")


def _rebuild():
    from issuesmith.resume import rebuild_from_p0

    return rebuild_from_p0(ISSUE)


def test_refusal_line_names_rebuild(line, capsys):
    capsys.readouterr()
    line.forge.body = line.forge.body.replace("- change b", "- change c")

    assert _resume() == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].startswith("error[") and err[1].startswith("hint:")
    assert f"resume {ISSUE} --rebuild" in err[1]
    assert str(line.worktree) in err[1] and "prepare" in err[1]


@pytest.mark.parametrize("line", ["prepare", "setup"], indirect=True)
def test_rebuild_deletes_branches_and_resumes_from_prepare(line):
    _push_branch(line)
    line.forge.body = line.forge.body.replace("- change b", "- change c")

    assert _rebuild() == 0
    assert not _ref_exists(line.remote, f"refs/heads/{BRANCH}")
    assert not line.worktree.exists()
    assert not _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert len(line.recovers) == 1
    recover = line.recovers[0]
    assert recover[recover.index("--from") + 1] == line.prepare_step

    assert line.prepare.run(line.ctx, line.cfg.steps[line.prepare_step]).status == "done"
    assert _git(line.worktree, "rev-parse", "HEAD") == _git(line.repo, "rev-parse", "origin/main")
    from issuesmith.design_snapshot import compare_snapshot

    assert compare_snapshot(line.worktree, line.forge.body) == "match"


def test_rebuild_without_remote_branch_skips_push(line):
    assert _rebuild() == 0
    assert not line.worktree.exists()
    assert not _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert len(line.recovers) == 1


def test_rebuild_changes_nothing_when_remote_cannot_be_read(line, capsys):
    _push_branch(line)
    _git(line.repo, "remote", "set-url", "origin", str(line.tmp_path / "missing.git"))
    capsys.readouterr()

    assert _rebuild() == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].startswith("error[") and err[1].startswith("hint:")
    assert line.worktree.is_dir()
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert _ref_exists(line.remote, f"refs/heads/{BRANCH}")
    assert line.recovers == []


def test_rebuild_stops_when_remote_delete_is_refused(line, capsys):
    _push_branch(line)
    hook = line.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _git(line.remote, "config", "core.hooksPath", str(hook.parent))
    capsys.readouterr()

    assert _rebuild() == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].startswith("error[") and err[1].startswith("hint:")
    assert line.worktree.is_dir()
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert _ref_exists(line.remote, f"refs/heads/{BRANCH}")
    assert line.recovers == []


def test_rebuild_stops_at_the_failing_git_command(line, capsys):
    _git(line.repo, "worktree", "lock", str(line.worktree))
    capsys.readouterr()

    assert _rebuild() == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].startswith("error[") and err[1].startswith("hint:")
    assert "worktree" in err[0] and "locked" in err[0]
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert line.recovers == []


def test_rebuild_without_recorded_worktree_changes_nothing(line):
    line.cfg.paths.exec_jsonl.unlink()

    assert _rebuild() == 1
    assert line.worktree.is_dir()
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert line.recovers == []


def test_rebuild_with_detached_head_changes_nothing(line):
    _git(line.worktree, "checkout", "-q", "--detach")

    assert _rebuild() == 1
    assert line.worktree.is_dir()
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert line.recovers == []


def test_rebuild_without_prepare_step_changes_nothing(line):
    from issuesmith.config import reset_config_cache

    path = line.tmp_path / "issuesmith.yaml"
    text = path.read_text().replace("issuesmith.lines.develop.prepare", "issuesmith.lines.develop.implement")
    path.write_text(text)
    reset_config_cache()

    assert _rebuild() == 1
    assert line.worktree.is_dir()
    assert _ref_exists(line.repo, f"refs/heads/{BRANCH}")
    assert line.recovers == []


@pytest.mark.parametrize("other", [["--from", "implement"], ["--phase", "develop"]])
def test_cli_rebuild_with_from_or_phase_is_a_usage_error(tmp_path, other):
    import os
    import sys

    (tmp_path / "issuesmith.yaml").write_text(_CONFIG.format(prepare="prepare"))
    env = {**os.environ, "ISSUESMITH_CONFIG": str(tmp_path / "issuesmith.yaml")}
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "resume", str(ISSUE), "--rebuild", *other],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env=env,
    )
    assert proc.returncode == 2
    assert "--rebuild" in proc.stderr


@pytest.mark.parametrize(
    "other",
    [["--force"], ["--mark-done", "prepare"], ["--workflow", "w"], ["--handler", "develop"]],
)
def test_cli_rebuild_rejects_from_step_options(monkeypatch, other):
    import issuesmith.resume as resume_mod
    from issuesmith.cli import _cmd_resume

    calls: list[int] = []
    monkeypatch.setattr(resume_mod, "rebuild_from_p0", lambda issue: calls.append(issue) or 0)
    with pytest.raises(SystemExit) as exc:
        _cmd_resume([str(ISSUE), "--rebuild", *other])
    assert exc.value.code == 2
    assert calls == []


def test_cli_rebuild_runs_rebuild(monkeypatch):
    import issuesmith.resume as resume_mod
    from issuesmith.cli import _cmd_resume

    calls: list[int] = []
    monkeypatch.setattr(resume_mod, "rebuild_from_p0", lambda issue: calls.append(issue) or 0)
    assert _cmd_resume([str(ISSUE), "--rebuild"]) == 0
    assert calls == [ISSUE]
