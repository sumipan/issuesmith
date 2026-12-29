"""``resume`` catches the worktree up with its base, clears stale results, rebuilds, parks and queues.

Real git (bare origin, host clone, worktree), a ghdag ``LocalForge``, a real ``QueueStore`` and real
result / done-marker files.  Only the ``ghdag dag recover`` child process and, for one git
subcommand at a time, the ability to start git are faked.
"""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from ghdag.dag import DONE_SUCCESS
from ghdag.forge import LocalForge

BRANCH = "feat/work"
STEPS = ("prepare", "implement", "verify")

_CONFIG = """\
repo: example/host
supported_repos: [example/host]
label_namespace: issuesmith
engines:
  implementation:
    heavy: [[cursor, auto]]
concurrency:
  default: 1
phases:
  - name: develop
    role: implementation
    entry_step: prepare
    handler: develop
    steps: [prepare, implement, verify]
    advance_when: [deps_terminal]
steps:
  prepare: {module: issuesmith.lines.develop.prepare}
  implement: {module: issuesmith.lines.develop.implement}
  verify: {module: issuesmith.lines.develop.verify}
"""


def git(cwd, *args, check=True):
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if check:
        assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def commit_file(repo, name, text, message):
    (Path(repo) / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)


def remote_ref(env, branch=BRANCH):
    return git(env.origin, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from issuesmith import resume as resume_mod
    from issuesmith.config import get_config, reset_config_cache

    root = tmp_path / "root"
    root.mkdir()
    (root / "issuesmith.yaml").write_text(_CONFIG)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(root / "issuesmith.yaml"))
    reset_config_cache()
    cfg = get_config()

    origin, host, worktree = tmp_path / "origin.git", tmp_path / "host", root / "wt"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(host)], check=True)
    git(host, "config", "user.email", "t@example.com")
    git(host, "config", "user.name", "t")
    commit_file(host, "shared.txt", "base line\n", "init")
    git(host, "remote", "add", "origin", str(origin))
    git(host, "push", "-q", "-u", "origin", "main")
    git(host, "worktree", "add", "-q", "-b", BRANCH, str(worktree))
    commit_file(worktree, "mine.txt", "mine\n", "work")
    git(worktree, "push", "-q", "-u", "origin", BRANCH)

    forge = LocalForge(tmp_path / "forge")
    sections = cfg.sections
    body = "```yaml\nbase_branch: main\n```\n\n"
    issue = forge.issue_create("work", body)
    monkeypatch.setattr(resume_mod, "get_forge", lambda *a, **k: forge)

    results = tmp_path / "results"
    results.mkdir()
    cfg.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    cfg.paths.done_dir.mkdir(parents=True, exist_ok=True)
    uuids = {s: f"uuid-{s}" for s in STEPS}
    result_files = {s: results / f"{s}.md" for s in STEPS}

    def write_records(wt_text):
        with cfg.paths.exec_jsonl.open("w", encoding="utf-8") as fh:
            for i, step in enumerate(STEPS):
                rec = {
                    "uuid": uuids[step],
                    "idempotency_key": f"issuesmith:develop:{issue}",
                    "command": f"python3 -m issuesmith step {step} worktree_path={wt_text}",
                    "depends": [uuids[STEPS[i - 1]]] if i else [],
                    "annotations": {"step_name": step},
                    "result_path": str(result_files[step]),
                }
                fh.write(json.dumps(rec) + "\n")

    write_records(worktree)

    calls = SimpleNamespace(recovers=[], rc=0, no_git=None)
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if list(cmd[1:5]) == ["-m", "ghdag", "dag", "recover"] and "--issue" in cmd:
            calls.recovers.append(list(cmd))
            return subprocess.CompletedProcess(cmd, calls.rc)
        if calls.no_git and cmd[0] == "git" and cmd[3] == calls.no_git:
            raise OSError("git cannot be started")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    yield SimpleNamespace(
        cfg=cfg, forge=forge, issue=issue, sections=sections, root=root, origin=origin, host=host,
        worktree=worktree, calls=calls, uuids=uuids, results=result_files, write_records=write_records,
        tmp_path=tmp_path,
    )
    reset_config_cache()


def resume(env, **kw):
    from issuesmith.resume import resume as run

    kw.setdefault("from_step", "implement")
    return run(env.issue, **kw)


def advance_main(env, name="other.txt", text="other\n"):
    commit_file(env.host, name, text, "advance main")
    git(env.host, "push", "-q", "origin", "main")
    return git(env.host, "rev-parse", "HEAD")


def other_clone_pushes(env):
    other = env.tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(env.origin), str(other)], check=True)
    git(other, "config", "user.email", "o@example.com")
    git(other, "config", "user.name", "o")
    git(other, "checkout", "-q", BRANCH)
    commit_file(other, "theirs.txt", "theirs\n", "theirs")
    git(other, "push", "-q", "origin", BRANCH)
    return git(other, "rev-parse", "HEAD")


def is_ancestor(repo, sha):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, "HEAD"]).returncode == 0


# 1. base fetch and rebase; 7. worktree path lookup

@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative_to_root"])
def test_worktree_found_from_records_is_rebased_onto_fetched_base(env, relative):
    env.write_records("wt" if relative else env.worktree)
    base = advance_main(env)
    assert not is_ancestor(env.worktree, base)
    assert resume(env) == 0
    assert is_ancestor(env.worktree, base)
    assert len(env.calls.recovers) == 1


@pytest.mark.parametrize("route", ["order_named_in_record", "frozen_order_of_issue"])
def test_worktree_found_through_an_order_file(env, route):
    jobs = env.root / "jobs"
    jobs.mkdir(exist_ok=True)
    order = jobs / "1-shell-order-a.md"
    named = route == "order_named_in_record"
    marker_text = "" if named else f"issue_number={env.issue} "
    order.write_text(f"{marker_text}target_worktree_path={env.worktree}\n")
    env.write_records("unused")
    replacement = str(order) if named else "none"
    text = env.cfg.paths.exec_jsonl.read_text().replace("worktree_path=unused", replacement)
    env.cfg.paths.exec_jsonl.write_text(text)
    base = advance_main(env)
    assert resume(env) == 0
    assert is_ancestor(env.worktree, base)


@pytest.mark.parametrize("where", ["pushed", "local_only"])
def test_rebase_conflict_raises_andon_and_leaves_worktree_untouched(env, capsys, where):
    commit_file(env.worktree, "shared.txt", "branch line\n", "branch edit")
    if where == "pushed":
        git(env.worktree, "push", "-q", "origin", BRANCH)
    else:
        git(env.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    head = git(env.worktree, "rev-parse", "HEAD")
    advance_main(env, "shared.txt", "main line\n")

    assert resume(env) != 0
    assert git(env.worktree, "rev-parse", "HEAD") == head
    assert not Path(git(env.worktree, "rev-parse", "--path-format=absolute", "--git-path", "rebase-merge")).exists()
    assert git(env.worktree, "status", "--porcelain") == ""
    andons = [c for c in env.forge.get_issue_comments(env.issue) if "```andon" in c["body"]]
    assert len(andons) == 1
    assert env.calls.recovers == []
    assert remote_ref(env) == (head if where == "pushed" else "")


def test_failing_fetch_stops_the_restart(env, capsys):
    git(env.worktree, "remote", "set-url", "origin", str(env.tmp_path / "missing.git"))
    capsys.readouterr()
    assert resume(env) != 0
    assert env.calls.recovers == []
    assert capsys.readouterr().err.strip()


# 2. remote branch absent / unreadable

def test_absent_remote_branch_is_not_pushed(env):
    git(env.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    base = advance_main(env)
    assert resume(env) == 0
    assert is_ancestor(env.worktree, base)
    assert remote_ref(env) == ""


def test_unreadable_remote_branch_warns_and_is_not_pushed(env, capsys):
    git(env.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    advance_main(env)
    env.calls.no_git = "ls-remote"
    capsys.readouterr()
    assert resume(env) == 0
    assert capsys.readouterr().err.strip()
    assert remote_ref(env) == ""


# 3. push after catch-up

def test_branch_is_pushed_when_remote_was_at_old_head(env):
    old = git(env.worktree, "rev-parse", "HEAD")
    assert remote_ref(env) == old
    advance_main(env)
    assert resume(env) == 0
    new = git(env.worktree, "rev-parse", "HEAD")
    assert new != old
    assert remote_ref(env) == new


def test_branch_with_other_remote_commits_is_not_overwritten(env):
    theirs = other_clone_pushes(env)
    advance_main(env)
    assert resume(env) == 0
    assert remote_ref(env) == theirs


def test_rejected_push_fails_the_restart(env):
    advance_main(env)
    old = remote_ref(env)
    hooks = env.origin / "hooks"
    hooks.mkdir(exist_ok=True)
    git(env.origin, "config", "core.hooksPath", str(hooks))
    hook = hooks / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
    hook.chmod(0o755)
    assert resume(env) != 0
    assert env.calls.recovers == []
    assert remote_ref(env) == old


# 4. stale results and done markers

def seed_results(env, success=("prepare", "implement")):
    for step in STEPS:
        env.results[step].write_text(f"PIPELINE_STATUS: {step}\n")
    for step in success:
        (env.cfg.paths.done_dir / env.uuids[step]).write_text(f"{DONE_SUCCESS}\n")


def marker(env, step):
    return (env.cfg.paths.done_dir / env.uuids[step]).exists()


def test_results_of_rerun_steps_are_deleted_and_succeeded_ones_kept(env):
    seed_results(env)
    assert resume(env) == 0
    assert env.results["prepare"].exists() and env.results["implement"].exists()
    assert not env.results["verify"].exists()
    assert marker(env, "prepare") and marker(env, "implement")
    assert len(env.calls.recovers) == 1


def test_force_clears_results_and_markers_from_the_step_on(env):
    seed_results(env)
    assert resume(env, force=True) == 0
    assert env.results["prepare"].exists() and marker(env, "prepare")
    assert not env.results["implement"].exists() and not marker(env, "implement")
    assert not env.results["verify"].exists()


def test_queued_resume_applies_the_stored_force(env):
    from issuesmith.queue_store import ResumePayload
    from issuesmith.resume import dispatch_queued_from_step_resume

    seed_results(env)
    payload = ResumePayload(from_step="implement", handler="develop", workflow="issuesmith", force=True)
    assert dispatch_queued_from_step_resume(env.issue, payload) == 0
    assert not env.results["implement"].exists() and not marker(env, "implement")
    assert marker(env, "prepare")
    assert "--from" in env.calls.recovers[0] and "implement" in env.calls.recovers[0]


def test_failed_recover_is_reported(env):
    env.calls.rc = 3
    assert resume(env) == 3


def test_push_that_cannot_be_started_fails_the_restart(env):
    advance_main(env)
    env.calls.no_git = "push"
    assert resume(env) != 0
    assert env.calls.recovers == []


def test_unreadable_branch_snapshot_warns_and_continues(env, capsys):
    env.calls.no_git = "branch"
    capsys.readouterr()
    assert resume(env) == 0
    assert capsys.readouterr().err.strip()
    assert len(env.calls.recovers) == 1


def test_result_that_cannot_be_deleted_does_not_stop_the_restart(env):
    env.results["verify"].mkdir()
    (env.results["verify"] / "keep").write_text("x")
    assert resume(env) == 0
    assert env.results["verify"].is_dir()


def fail_step(env, step):
    (env.cfg.paths.done_dir / env.uuids[step]).write_text("exit 1\n")


def test_marking_a_failed_upstream_step_done_lets_the_restart_run(env, capsys):
    fail_step(env, "prepare")
    assert resume(env) != 0
    assert env.calls.recovers == []
    capsys.readouterr()
    assert resume(env, mark_done=["prepare"]) == 0
    assert (env.cfg.paths.done_dir / env.uuids["prepare"]).read_text().startswith(DONE_SUCCESS)
    assert len(env.calls.recovers) == 1
    assert capsys.readouterr().err.strip()


@pytest.mark.parametrize("names", [["missing"], ["verify"], ["prepare"]], ids=["unknown", "downstream", "succeeded"])
def test_invalid_mark_done_is_refused(env, names):
    if names == ["prepare"]:
        (env.cfg.paths.done_dir / env.uuids["prepare"]).write_text(f"{DONE_SUCCESS}\n")
    assert resume(env, mark_done=names) != 0
    assert env.calls.recovers == []


# 5. rebuild

def test_rebuild_removes_worktree_and_branches_then_restarts_from_prepare(env):
    from issuesmith.resume import rebuild_from_p0

    assert remote_ref(env)
    assert rebuild_from_p0(env.issue) == 0
    assert not env.worktree.exists()
    assert git(env.host, "branch", "--list", BRANCH) == ""
    assert remote_ref(env) == ""
    (cmd,) = env.calls.recovers
    assert cmd[cmd.index("--from") + 1] == "prepare"


def test_rebuild_stops_when_git_cannot_be_started(env, capsys):
    from issuesmith.resume import rebuild_from_p0

    env.calls.no_git = "worktree"
    capsys.readouterr()
    assert rebuild_from_p0(env.issue) != 0
    assert remote_ref(env)
    assert env.worktree.is_dir()
    assert env.calls.recovers == []


# 6. parking, queuing and phase resume

def snapshot():
    from issuesmith.queue_store import QueueStore

    return QueueStore().snapshot()


def stored_payload(snap, rid):
    from issuesmith.queue_store import RESUME_PAYLOAD_META_KEY

    return snap.request_meta[rid][RESUME_PAYLOAD_META_KEY]


def test_resume_with_open_dependency_is_parked_with_its_payload(env, capsys):
    dep = env.forge.issue_create("dep", "open dependency")
    heading = env.sections["dependencies"]
    body = f"```yaml\nbase_branch: main\n```\n\n## {heading}\n\n- #{dep}\n"
    env.forge.issue_update(env.issue, body=body)
    capsys.readouterr()

    assert resume(env, force=True) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "parked"
    snap = snapshot()
    assert [r.issue for r in snap.requests.values()] == [env.issue]
    payload = stored_payload(snap, out["request_id"])
    assert (payload["from_step"], payload["handler"], payload["force"]) == ("implement", "develop", True)
    assert env.calls.recovers == []


def test_resume_does_not_start_phase_when_issue_cannot_be_read(env, capsys, monkeypatch):
    from ghdag.forge import LocalForge

    real = LocalForge.issue_get
    seen = {"n": 0}

    def flaky(self, number, fields=None):
        if fields and "state" in fields and number == env.issue:
            seen["n"] += 1
            raise RuntimeError("forge down")
        return real(self, number, fields=fields)

    monkeypatch.setattr(LocalForge, "issue_get", flaky)
    capsys.readouterr()

    assert resume(env, force=True) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "parked"
    assert seen["n"] >= 1
    assert env.calls.recovers == []
    payload = stored_payload(snapshot(), out["request_id"])
    assert payload["from_step"] == "implement"


def test_resume_without_free_engine_slot_is_queued_with_its_payload(env, capsys):
    from issuesmith.queue_store import QueueStore

    QueueStore().add_in_flight(env.issue + 1, "cursor", role="implementation", phase="develop")
    capsys.readouterr()

    assert resume(env, force=True) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "queued"
    snap = snapshot()
    (req,) = snap.requests.values()
    assert (req.issue, req.phase, req.priority) == (env.issue, "develop", "high")
    payload = stored_payload(snap, out["request_id"])
    assert (payload["from_step"], payload["handler"], payload["force"]) == ("implement", "develop", True)
    assert env.calls.recovers == []


def test_resume_phase_adds_a_high_priority_request(env, capsys):
    capsys.readouterr()
    assert resume(env, from_step=None, phase="develop") == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["created"] is True
    (req,) = snapshot().requests.values()
    assert (req.issue, req.phase, req.priority) == (env.issue, "develop", "high")
    assert req.request_id == out["request_id"]
    assert env.calls.recovers == []
