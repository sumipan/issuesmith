"""Reference develop line acceptance tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from issuesmith.andon import list_open
from issuesmith.config import reset_config_cache
from issuesmith.language import EN
from tests.workflows._develop_host import (
    _REPO_ROOT,
    _broken_acceptance_issue_body,
    _cross_repo_issue_body,
    _git,
    _issue_body,
    _issue_comments,
    _labels,
    _run_dag_once,
    _run_until,
    _set_fake_engine_mode,
    _watch_once,
)

_BUMP_SUBJECT_PREFIX = "chore: bump version to "


def _open_andons_diagnostic(client) -> str:
    """Format open Andons for pytest failures (refs #8596)."""
    open_andons = list_open(client)
    if not open_andons:
        return "open andons: (none)"
    lines: list[str] = []
    for andon in open_andons:
        lines.append(
            "kind="
            f"{andon.kind!r} rule_id={andon.rule_id!r} summary={andon.summary!r} "
            f"evidence={andon.evidence!r}"
        )
    return "open andons:\n" + "\n".join(lines)


def _assert_outcome_done(client, outcome: str) -> None:
    assert outcome == "done", f"expected done, got {outcome!r}\n{_open_andons_diagnostic(client)}"


def test_run_until_reports_unexpected_andon(monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #8596 — unexpected Andon diagnostics include kind, rule_id, summary, evidence."""
    from issuesmith.andon import Andon

    sample = Andon(
        id="issuesmith:1:merge:0",
        kind="broken",
        issue=1,
        step="merge",
        summary="merge: could not commit gate auto-fixes",
        evidence="Author identity unknown",
        rule_id="merge.gate_autofix",
    )
    monkeypatch.setattr(sys.modules[__name__], "list_open", lambda _client: [sample])
    with pytest.raises(AssertionError) as exc_info:
        _assert_outcome_done(MagicMock(), "andon")
    message = str(exc_info.value)
    assert sample.kind in message
    assert sample.rule_id in message
    assert sample.summary in message
    assert sample.evidence in message

def test_run_dag_once_stops_runner_that_never_finishes(tmp_path: Path, runner_procs) -> None:
    """refs #7257 AC1: timeout stops runner and task when the queue never finishes."""
    host = tmp_path
    jobs = host / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    pid_file = jobs / "never-ends.pid"
    task_script = jobs / "never_ends_sleep.py"
    task_script.write_text(
        textwrap.dedent(
            f"""\
            import os
            import signal
            from pathlib import Path

            Path({str(pid_file)!r}).write_text(str(os.getpid()))
            signal.pause()
            """
        ),
        encoding="utf-8",
    )
    order = jobs / "20261118120000-shell-order-never-ends.md"
    order.write_text(f"exec python3 {task_script}\n", encoding="utf-8")
    exec_path = jobs / "exec.jsonl"
    exec_path.write_text(
        json.dumps(
            {
                "uuid": "never-ends",
                "command": f"bash -o pipefail {order}",
                "idempotency_key": "develop-line-test:never-ends",
                "result_path": "jobs/never-ends-result.md",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
    }
    with pytest.raises(pytest.fail.Exception) as excinfo:
        _run_dag_once(env, host, timeout_sec=2.0)
    msg = str(excinfo.value)
    assert str(exec_path) in msg
    assert "never-ends" in msg
    assert runner_procs
    for proc in runner_procs:
        assert proc.poll() is not None
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)

def test_issue_flows_when_host_is_not_target_checkout(cross_repo_same_target_env) -> None:
    host, client, env, host_slug, target_slug, target_checkout, external_dir = (
        cross_repo_same_target_env
    )
    number = client.issue_create(
        "cross same target",
        _cross_repo_issue_body(host_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    show = _git(target_checkout, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    host_wt = _git(host, "worktree", "list", "--porcelain")
    assert host_wt.returncode == 0, host_wt.stderr
    host_wt_paths = [
        line[9:] for line in host_wt.stdout.splitlines() if line.startswith("worktree ")
    ]
    assert len(host_wt_paths) == 1
    assert host_wt_paths[0] == str(host.resolve())
    host_branches = _git(host, "branch", "--list", "feat/*")
    assert not host_branches.stdout.strip()
    clone_dir = external_dir / target_slug.split("/")[-1]
    clone_wt = _git(clone_dir, "worktree", "list")
    assert f"issue-{number}-" not in clone_wt.stdout
    clone_branches = _git(clone_dir, "branch", "--list", f"feat/issue-{number}-*")
    assert not clone_branches.stdout.strip()

def test_issue_flows_to_other_target_repo_when_host_is_not_target_checkout(
    cross_repo_other_target_env,
) -> None:
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    number = client.issue_create(
        "cross other target",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    show = _git(target_checkout, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    pulls = client.pr_list(state="all", repo=target_slug)
    head_prefix = f"feat/issue-{number}-"
    merged = [
        p
        for p in pulls
        if str(p.get("headRefName") or "").startswith(head_prefix)
        and str(p.get("state") or "").upper() == "CLOSED"
    ]
    assert merged, f"expected merged PR on {target_slug}, got {pulls!r}"
    pr = client.pr_get(int(merged[0]["number"]), repo=target_slug)
    body = str(pr.get("body") or "")
    assert f"Refs {host_slug}#{number}" in body
    assert "Closes " not in body
    reason = client.issue_get(number, fields=["state_reason"])["state_reason"]
    assert reason == "completed"

def test_issue_flows_from_ready_to_done_on_local_forge(host_env) -> None:
    host, client, env, _slug = host_env
    number = client.issue_create("develop line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    forge_used = Path(getattr(client, "_root", env["GHDAG_FORGE_ROOT"]))
    pulls = client.pr_list(state="all")
    issue_ref = re.compile(rf"(?<!\d)#{number}(?!\d)")
    pr_candidates = [
        p
        for p in pulls
        if issue_ref.search(str(p.get("title") or ""))
        and str(p.get("headRefName") or "").startswith(f"feat/issue-{number}-")
    ]
    assert pr_candidates, f"expected PR for issue #{number}, got {pulls!r}"
    pr = pr_candidates[0]
    pr_num = int(pr["number"])
    head = str(pr.get("headRefName") or "")
    assert head.startswith(f"feat/issue-{number}-"), head
    assert str(pr.get("state") or "").upper() == "CLOSED", pr
    pull_path = forge_used / ".forge" / "pulls" / f"{pr_num}.json"
    assert pull_path.is_file(), f"missing local-forge pull record: {pull_path}"
    pull = json.loads(pull_path.read_text(encoding="utf-8"))
    assert pull.get("merged") is True, pull

def test_review_repair_breaking_tests_blocks_merge(host_env) -> None:
    """Refs sumipan/issuesmith#7676 AC7 — review repair is lint/tests re-checked."""
    host, client, env, _slug = host_env
    main_feature = _git(host, "show", "main:src/feature.py")
    assert main_feature.returncode == 0
    assert "VALUE = 1" in main_feature.stdout
    _set_fake_engine_mode(host, "review_repair_breaks_tests")
    number = client.issue_create("review recheck", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels
    after = _git(host, "show", "main:src/feature.py")
    assert after.returncode == 0
    assert after.stdout == main_feature.stdout

def test_verify_violation_repaired_by_repair_step_reaches_done(host_env) -> None:
    """refs #9456 AC3: lint violation is fixed by repair and develop completes."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "repair_fixes_lint")
    number = client.issue_create("repair fixes lint", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=80)
    _assert_outcome_done(client, outcome)
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels


def test_repair_gave_up_raises_repair_andon(host_env) -> None:
    """refs #9456 AC4: repair gave up opens repair.gave_up decision andon."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "repair_gives_up")
    number = client.issue_create("repair gives up", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon", _open_andons_diagnostic(client)
    open_andons = list_open(client)
    assert open_andons
    andon = next((a for a in open_andons if a.rule_id == "repair.gave_up"), None)
    assert andon is not None, _open_andons_diagnostic(client)
    assert andon.kind == "decision"


def test_failing_verify_raises_andon_and_resume_continues_from_verify(
    host_env,
) -> None:
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "bad_lint")
    number = client.issue_create("repair line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=60)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    assert open_andons[0].kind == "decision"
    andon_id = open_andons[0].id
    _set_fake_engine_mode(host, "good")
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "andon", "answer", andon_id, "resume"],
        cwd=host,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"

def test_no_pr_target_clones_from_configured_remote(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC1 — prepare clones from target_remotes bare path."""
    host, client, env, target_slug, origin, external_dir, bare_path = no_pr_target_env
    clone_dir = external_dir / target_slug.split("/")[-1]
    assert not clone_dir.exists()
    number = client.issue_create("no pr clone", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    for _ in range(40):
        if clone_dir.is_dir():
            break
        _watch_once(env, host)
        _run_dag_once(env, host)
    assert clone_dir.is_dir(), "prepare did not create external clone"
    remote = _git(clone_dir, "remote", "get-url", "origin")
    assert remote.returncode == 0, remote.stderr
    assert Path(remote.stdout.strip()).resolve() == Path(bare_path).resolve()

def test_no_pr_target_merges_by_fast_forward(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC2 — merge fast-forwards base without opening a PR."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    main_before = _git(origin, "rev-parse", "main").stdout.strip()
    number = client.issue_create("no pr merge", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    labels = _labels(client, number)
    assert "issuesmith:develop-done" in labels
    state = client.issue_get(number, fields=["state"])["state"]
    assert state == "CLOSED"
    main_after = _git(origin, "rev-parse", "main").stdout.strip()
    assert _git(
        origin, "merge-base", "--is-ancestor", main_before, main_after
    ).returncode == 0
    show = _git(origin, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 2" in show.stdout
    comments = _issue_comments(client, number)
    assert any("without a pull request" in body for body in comments)
    assert any(main_after in body for body in comments)
    pulls = client.pr_list(state="all", repo=target_slug)
    assert not pulls

def test_no_pr_target_rebases_when_base_advanced(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC3 — merge rebases cleanly when base moves during review."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    _set_fake_engine_mode(host, "review_advance_clean")
    main_before = _git(origin, "rev-parse", "main").stdout.strip()
    number = client.issue_create("no pr rebase", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    merges = _git(origin, "rev-list", "--merges", f"{main_before}..main")
    assert merges.returncode == 0, merges.stderr
    assert not merges.stdout.strip()
    feature = _git(origin, "show", "main:src/feature.py")
    assert "VALUE = 2" in feature.stdout
    other = _git(origin, "show", "main:src/other.py")
    assert other.returncode == 0, other.stderr
    assert "OTHER = 1" in other.stdout

def test_no_pr_target_rebase_conflict_stops_with_andon(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 AC4 — rebase conflict on merge opens blocked andon."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    _set_fake_engine_mode(host, "review_advance_conflict")
    number = client.issue_create("no pr conflict", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=60)
    assert outcome == "andon"
    open_andons = list_open(client)
    diag = _open_andons_diagnostic(client)
    assert open_andons, diag
    andon = next((a for a in open_andons if a.rule_id == "merge.rebase_conflict"), None)
    assert andon is not None, diag
    assert andon.kind == "blocked"
    show = _git(origin, "show", "main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 3" in show.stdout
    state = client.issue_get(number, fields=["state"])["state"]
    assert state != "CLOSED"

def test_no_pr_merge_commits_gate_autofix_on_bare_main(no_pr_target_env) -> None:
    """refs sumipan/nexus#7391 — merge commits verify lint autofixes before no-PR push."""
    host, client, env, target_slug, origin, _external_dir, _bare_path = no_pr_target_env
    # Leaves a tracked, uncommitted fix in the worktree whether or not ruff
    # is on PATH, so the result does not depend on the lint gate's autofix.
    _set_fake_engine_mode(host, "autofix_tracked")
    number = client.issue_create("no pr autofix", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    _assert_outcome_done(client, outcome)
    feature = _git(origin, "show", "main:src/feature.py")
    assert feature.returncode == 0, feature.stderr
    assert feature.stdout == "VALUE = 2\n"
    subjects = _git(origin, "log", "--format=%s", "main").stdout.splitlines()
    assert "Apply gate auto-fixes" in subjects

def test_milestone_parent_stops_at_prepare(host_env) -> None:
    """refs #7357: scope:milestone parents stop at prepare before a worktree exists."""
    host, client, env, _slug = host_env
    number = client.issue_create("milestone parent", _issue_body())
    client.issue_update(
        number,
        labels_add=["issuesmith:develop-ready", "scope:milestone"],
    )
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "prepare"
    assert andon.rule_id == "prepare.milestone_parent"
    assert andon.summary == EN.messages["prepare.milestone_parent"]
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels
    host_wt = _git(host, "worktree", "list", "--porcelain")
    assert host_wt.returncode == 0, host_wt.stderr
    host_wt_paths = [
        line[9:] for line in host_wt.stdout.splitlines() if line.startswith("worktree ")
    ]
    assert len(host_wt_paths) == 1
    assert not _git(host, "branch", "--list", f"feat/issue-{number}-*").stdout.strip()

def test_milestone_parent_stops_at_prepare_when_host_is_detached(
    cross_repo_same_target_env,
) -> None:
    """refs #7357: milestone blocking uses Issue labels only on a detached host."""
    host, client, env, host_slug, target_slug, target_checkout, external_dir = (
        cross_repo_same_target_env
    )
    number = client.issue_create(
        "milestone parent detached",
        _cross_repo_issue_body(host_slug),
    )
    client.issue_update(
        number,
        labels_add=["issuesmith:develop-ready", "scope:milestone"],
    )
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.step == "prepare"
    assert andon.rule_id == "prepare.milestone_parent"
    clone_dir = external_dir / target_slug.split("/")[-1]
    clone_wt = _git(clone_dir, "worktree", "list")
    assert f"issue-{number}-" not in clone_wt.stdout
    assert not _git(target_checkout, "branch", "--list", f"feat/issue-{number}-*").stdout.strip()

def test_broken_acceptance_yaml_stops_at_prepare(host_env) -> None:
    """refs #7258 AC2: invalid Acceptance Criteria YAML blocks prepare (non-repairable)."""
    host, client, env, _slug = host_env
    number = client.issue_create("broken ac yaml", _broken_acceptance_issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=40)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "prepare"
    assert "failed to parse the YAML block" in andon.summary
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels

def test_out_of_allow_paths_change_stops_at_verify(host_env) -> None:
    """refs #7258 AC3a: changes outside allow_paths stop at verify with a widen option."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "out_of_scope")
    number = client.issue_create("out of scope", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = open_andons[0]
    assert andon.kind == "decision"
    assert andon.step == "verify"
    assert any(opt == "widen:docs/note.md" for opt in andon.options)
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels

def test_unmet_acceptance_contract_stops_at_verify(host_env) -> None:
    """refs #7258 AC3b: missing paths_must_exist paths stop at verify."""
    host, client, env, _slug = host_env
    body = _issue_body(acceptance_yaml="paths_must_exist:\n  - src/missing.py\npaths_must_not_exist: []")
    number = client.issue_create("unmet ac contract", body)
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    andon = next(a for a in open_andons if a.step == "verify")
    assert "ac_contract.paths_must_exist" in andon.summary
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels

def test_verify_passes_without_python_files_using_commands(command_gate_host_env) -> None:
    """Refs sumipan/issuesmith#7788 AC8 — command gates verify a non-Python target."""
    host, client, env, _slug = command_gate_host_env
    _set_fake_engine_mode(host, "command_gate_good")
    number = client.issue_create(
        "command gate verify",
        textwrap.dedent(
            """\
            ```yaml
            target_repo: example/reference-host
            base_branch: main
            allow_paths:
              - src/**
            ```

            ## Task
            Set src/value.txt to 2.
            """
        ),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"

def test_base_conflict_stops_at_verify(host_env) -> None:
    """refs #7258 AC3c: base_freshness blocks merge when origin main conflicts."""
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "base_conflict")
    number = client.issue_create("base conflict", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=False, max_rounds=80)
    assert outcome == "andon"
    open_andons = list_open(client)
    assert open_andons
    assert any(a.step == "verify" for a in open_andons)
    show = _git(host, "show", "origin/main:src/feature.py")
    assert show.returncode == 0, show.stderr
    assert "VALUE = 3" in show.stdout
    labels = _labels(client, number)
    assert "issuesmith:develop-done" not in labels

def test_gate_autofix_is_committed_and_merged(host_env, tmp_path: Path) -> None:
    """refs #7408 AC1: an auto-fixed lint violation reaches the merged base."""
    if shutil.which("ruff") is None:
        pytest.skip("ruff is not on PATH; lint auto-fix does not run")
    host, client, env, _slug = host_env
    _set_fake_engine_mode(host, "autofix_lint")
    number = client.issue_create("autofix line", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"
    # The local forge records the PR merge without materialising base, so the
    # merged content is the PR head branch that merge pushed to origin.
    origin = tmp_path / "origin.git"
    refs = subprocess.run(
        [
            "git",
            "--git-dir",
            str(origin),
            "for-each-ref",
            "--format=%(refname)",
            f"refs/heads/feat/issue-{number}-*",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    assert len(refs) == 1, refs
    merged = subprocess.run(
        ["git", "--git-dir", str(origin), "show", f"{refs[0]}:src/feature.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert merged.returncode == 0, merged.stderr
    assert merged.stdout == "VALUE = 2\n"
    subjects = subprocess.run(
        ["git", "--git-dir", str(origin), "log", "--format=%s", f"main..{refs[0]}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()
    assert "Apply gate auto-fixes" in subjects

def test_merge_step_does_not_bump_version_with_pyproject(cross_repo_other_target_env) -> None:
    """Refs #9042 — cross-repo merge does not add publish bump commits."""
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    main_before = _git(target_checkout, "rev-parse", "main").stdout.strip()
    number = client.issue_create(
        "no bump on merge",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    subjects = _git(
        target_checkout, "log", "--format=%s", f"{main_before}..main"
    ).stdout.splitlines()
    bump_subjects = [s for s in subjects if s.startswith(_BUMP_SUBJECT_PREFIX)]
    assert bump_subjects == []
    pyproject = _git(target_checkout, "show", "main:pyproject.toml")
    assert pyproject.returncode == 0, pyproject.stderr
    assert 'version = "0.0.0"' in pyproject.stdout


def test_merge_step_ignores_version_policy_pyproject(cross_repo_other_target_env) -> None:
    """Refs #9042 — host version.policy pyproject does not re-enable publish bumps."""
    host, client, env, host_slug, target_slug, target_checkout, _external_dir = (
        cross_repo_other_target_env
    )
    cfg_path = host / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["version"] = {"policy": "pyproject"}
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    reset_config_cache()
    main_before = _git(target_checkout, "rev-parse", "main").stdout.strip()
    number = client.issue_create(
        "pyproject policy ignored",
        _cross_repo_issue_body(target_slug),
    )
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    assert outcome == "done"
    subjects = _git(
        target_checkout, "log", "--format=%s", f"{main_before}..main"
    ).stdout.splitlines()
    bump_subjects = [s for s in subjects if s.startswith(_BUMP_SUBJECT_PREFIX)]
    assert bump_subjects == []
    pyproject = _git(target_checkout, "show", "main:pyproject.toml")
    assert 'version = "0.0.0"' in pyproject.stdout


def _result_comment_lines(comments: list[str]) -> list[str] | None:
    from issuesmith.verbs.finalize import RESULT_MARKER

    for body in comments:
        if body.lstrip().startswith(RESULT_MARKER):
            return body.splitlines()
    return None

def test_merge_step_writes_result_comment(host_env) -> None:
    """Refs #7964 — merge step writes the issuesmith result marker comment."""
    from issuesmith.verbs.finalize import RESULT_MARKER, read_result

    host, client, env, slug = host_env
    number = client.issue_create("result comment", _issue_body())
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True, max_rounds=60)
    assert outcome == "done"
    lines = _result_comment_lines(_issue_comments(client, number))
    assert lines is not None
    assert lines[0].strip() == RESULT_MARKER
    assert lines[1].startswith("target_repo: ")
    assert lines[2].startswith("pr: ")
    assert lines[3].startswith("merge_commit: ")
    assert lines[4].startswith("version: ")
    parsed = read_result(client, number)
    assert parsed is not None
    assert parsed["target_repo"] == slug
    assert parsed["pr"].startswith("https://")

def test_no_pr_target_writes_result_comment(no_pr_target_env) -> None:
    """Refs #7964 — no-PR merge writes result with dash pr and base SHA."""
    from issuesmith.verbs.finalize import read_result

    host, client, env, target_slug, origin, *_rest = no_pr_target_env
    number = client.issue_create("no pr result", _cross_repo_issue_body(target_slug))
    client.issue_update(number, labels_add=["issuesmith:develop-ready"])
    outcome = _run_until(client, number, env, host, expect_done=True)
    _assert_outcome_done(client, outcome)
    main_after = _git(origin, "rev-parse", "main").stdout.strip()
    parsed = read_result(client, number)
    assert parsed is not None
    assert parsed["pr"] == "-"
    assert parsed["merge_commit"] == main_after


def test_develop_line_template_omits_ghdag_reset_handler() -> None:
    """Refs #9445 — the bundled workflow no longer exposes issuesmith:reset."""
    template = (
        Path(__file__).resolve().parents[2]
        / "src/issuesmith/lines/develop/files/workflows/develop/workflow.yml"
    )
    data = yaml.safe_load(template.read_text(encoding="utf-8"))
    assert "reset_label" not in data
    triggers = data.get("triggers") or []
    assert not any(
        isinstance(entry, dict) and entry.get("label") == "issuesmith:reset"
        for entry in triggers
    )
    handlers = data.get("handlers") or {}
    assert "reset" not in handlers
    assert not any(
        isinstance(handler, dict) and handler.get("type") == "reset"
        for handler in handlers.values()
    )
