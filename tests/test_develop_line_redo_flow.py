"""Redo flow of the bundled develop line for ``verify`` and ``review``.

Covered: the redo entries ghdag reads from the extracted workflow; a ``pr_scope``
violation in ``verify`` that is rejected, repaired in the redone ``implement`` task
and then passes; a review rejection that reruns ``implement``, ``verify`` and
``review`` and ends with the re-review comment; the hook that raises the
``repair_limit`` andon when ghdag's redo limit is used up; and the rehearsal of both
check steps.

The line is extracted into ``tmp_path`` and driven through ``dispatch.main`` with the
``GHDAG_REDO_*`` variables ghdag sets on a rewind. Faked: the LLM replies (scripted
replies) and the repair runner (removes the stray file). The forge is the local one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.dag import Task, split_reply_block
from ghdag.forge import get_forge
from ghdag.metrics import TaskMetrics

from issuesmith import env as env_vars
from issuesmith.andon import from_comment
from issuesmith.config import get_config, reset_config_cache
from issuesmith.engine import scripted_replies
from issuesmith.lines import extract_line
from issuesmith.lines.develop.hooks import DevelopLineHooks
from issuesmith.ops import dispatch
from issuesmith.ops.redo_check import read_redo_section
from issuesmith.ops.rehearse import rehearse_check_steps

BRANCH = "feat"
_REVIEW_KEY = "review:review.md"
_REVIEW_PASS = "```ghdag\nstatus: ok\ncode: REVIEW_PASS\n```\n"
_REVIEW_FAILED = (
    "```ghdag\nstatus: failed\ncode: REVIEW_FAILED\nproblems:\n  - rename the helper\n```\n"
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class Line:
    def __init__(self, root: Path, work: Path, issue: int) -> None:
        self.root = root
        self.work = work
        self.issue = issue
        self.results = 0
        self.repairs: list[list[str]] = []

    def commit(self, name: str, text: str = "x\n") -> None:
        (self.work / name).write_text(text)
        _git(self.work, "add", name)
        _git(self.work, "commit", "-q", "-m", f"change {name}")
        _git(self.work, "push", "-q", "-f", "origin", BRANCH)

    def run(self, step: str, capsys, *, attempt: int | None = None, reason=None, previous=None):
        """Run one step like ghdag does; returns ``(exit_code, result_path)``."""
        for name in (env_vars.REDO_ATTEMPT, env_vars.REDO_REASON_PATH, env_vars.REDO_PREVIOUS_RESULT):
            self._mp.delenv(name, raising=False)
        if attempt is not None:
            self._mp.setenv(env_vars.REDO_ATTEMPT, str(attempt))
            if reason is not None:
                self._mp.setenv(env_vars.REDO_REASON_PATH, str(reason))
            if previous is not None:
                self._mp.setenv(env_vars.REDO_PREVIOUS_RESULT, str(previous))
        capsys.readouterr()
        code = dispatch.main(
            [
                step,
                f"issue_number={self.issue}",
                f"worktree_path={self.work}",
                f"branch={BRANCH}",
                "base_branch=main",
                "allow_paths=- ok.txt",
            ]
        )
        out = capsys.readouterr().out
        self.results += 1
        path = self.root / f"result-{self.results}-{step}.md"
        path.write_text(out, encoding="utf-8")
        return code, path

    def reply(self, path: Path):
        return split_reply_block(path.read_text())[1]

    def comments(self) -> str:
        return "\n".join(c["body"] for c in get_forge().get_issue_comments(self.issue))


@pytest.fixture
def line(tmp_path, monkeypatch, local_forge_root):
    root = tmp_path / "line"
    extract_line("develop", root)
    cfg_path = root / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    data["steps"]["verify"]["requires"] = ["pr_scope"]
    data["paths"]["metrics"] = str(tmp_path / "state" / "metrics.jsonl")
    data["paths"]["exec_jsonl"] = str(tmp_path / "state" / "exec.jsonl")
    data["paths"]["queue"] = str(tmp_path / "state" / "queue.jsonl")
    data["paths"]["queue_state"] = str(tmp_path / "state" / "queue_state.json")
    data["paths"]["queue_lock"] = str(tmp_path / "state" / "queue.lock")
    cfg_path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv(env_vars.CONFIG, str(cfg_path))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "GHDAG_TASK_UUID"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()

    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    work.mkdir()
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / "README.md").write_text("init\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", BRANCH)

    ac = get_config().sections["acceptance_criteria"]
    issue = int(get_forge().issue_create(get_config().repo, f"## {ac}\n\n- [ ] item one\n"))
    result = Line(root, work, issue)
    result._mp = monkeypatch
    result.commit("ok.txt")

    def fake_repair(violations, step_id, context):
        result.repairs.append([f"{step_id}:{v.rule_id}" for v in violations])
        stray = work / "stray.txt"
        if stray.exists():
            _git(work, "rm", "-q", "stray.txt")
            _git(work, "commit", "-q", "-m", "drop stray")
            _git(work, "push", "-q", "-f", "origin", BRANCH)
        return None

    monkeypatch.setattr(dispatch, "_run_repair_step", fake_repair)
    return result


def _ghdag_validate(workflows: Path) -> dict:
    ghdag = Path(sys.executable).parent / "ghdag"
    proc = subprocess.run(
        [str(ghdag), "validate", str(workflows), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_workflow_declares_redo_for_verify_and_review(line):
    report = _ghdag_validate(line.root / "workflows")
    assert report["valid"] is True
    redo = {row["check"]: row for row in report["redo"]}
    assert set(redo) == {"verify", "review"}
    assert redo["verify"]["from"] == "implement" and redo["verify"]["max"] == 8
    assert redo["verify"]["range"] == ["implement", "verify"]
    assert redo["review"]["from"] == "implement" and redo["review"]["max"] == 8
    assert redo["review"]["range"] == ["implement", "verify", "review"]


def test_extracted_config_checks_implement_and_keeps_repair_limit(line):
    steps = get_config().steps
    for name in ("verify", "review"):
        assert steps[name].check_of == "implement"
        assert steps[name].repair.max == 2
    assert steps["review"].recheck == ()


def test_verify_violation_is_repaired_in_the_redone_implement(line, capsys):
    line.commit("stray.txt")
    code, verify1 = line.run("verify", capsys)
    assert code == 0
    assert line.reply(verify1).status == "rejected"
    payload = read_redo_section(verify1)
    assert payload["step"] == "verify"
    assert payload["violations"][0]["rule_id"] == "pr_scope.out_of_allow"

    code, implement2 = line.run("implement", capsys, attempt=2, reason=verify1)
    assert code == 0
    assert line.reply(implement2).code == "IMPLEMENT_DONE"
    assert line.repairs == [["verify:pr_scope.out_of_allow"]]

    code, verify2 = line.run("verify", capsys, attempt=2, reason=verify1, previous=verify1)
    assert code == 0
    assert line.reply(verify2).status == "ok"


def test_review_rejection_reruns_the_range_and_posts_the_rereview_comment(line, capsys):
    _, verify1 = line.run("verify", capsys)
    assert line.reply(verify1).status == "ok"
    with scripted_replies({_REVIEW_KEY: _REVIEW_FAILED}):
        code, review1 = line.run("review", capsys)
    assert code == 0
    assert line.reply(review1).status == "rejected"
    payload = read_redo_section(review1)
    assert payload["step"] == "review"
    assert "rename the helper" in payload["previous_findings"]

    _, implement2 = line.run("implement", capsys, attempt=2, reason=review1, previous=None)
    assert line.reply(implement2).code == "IMPLEMENT_DONE"
    assert line.repairs == [["review:review.review"]]
    # verify's previous result is a pass, so its count starts over.
    _, verify2 = line.run("verify", capsys, attempt=2, reason=review1, previous=verify1)
    assert line.reply(verify2).status == "ok"
    assert read_redo_section(verify2) is None

    with scripted_replies({_REVIEW_KEY: _REVIEW_PASS}):
        code, review2 = line.run("review", capsys, attempt=2, reason=review1, previous=review1)
    assert code == 0
    assert line.reply(review2).status == "ok"
    expected = get_config().language.message(
        "review.passed_rereview", step="review", findings=payload["previous_findings"]
    )
    assert expected in line.comments()


def test_unquoted_review_finding_with_hash_reaches_the_redo_payload_whole(line, capsys):
    item = "a.py: step 7, the grep for Issue #123 criterion 3 is wrong"
    reply = f"```ghdag\nstatus: failed\ncode: REVIEW_FAILED\nproblems:\n  - {item}\n```\n"
    line.run("verify", capsys)
    with scripted_replies({_REVIEW_KEY: reply}):
        code, review1 = line.run("review", capsys)

    assert code == 0
    assert item in read_redo_section(review1)["previous_findings"]


def test_redo_limit_hook_raises_repair_limit_from_the_written_payload(line, capsys):
    line.commit("stray.txt")
    _, verify1 = line.run("verify", capsys)
    payload = read_redo_section(verify1)
    assert {"repairs", "initial_blocking", "history", "previous_findings"} <= set(payload)

    task = Task(
        uuid="u1",
        command="true",
        idempotency_key=f"{get_config().label_namespace}:develop:{line.issue}",
        annotations={"step_name": "verify"},
        result_path=str(verify1),
    )
    DevelopLineHooks().on_task_rejected("u1", task, 8, True, _metrics())

    records = [
        r for r in (from_comment(c["body"]) for c in get_forge().get_issue_comments(line.issue)) if r
    ]
    (record,) = records
    assert record.kind == "decision" and record.step == "verify"
    assert record.facts["trigger"] == "repair_limit"
    assert "redo limit" in record.summary


def _metrics() -> TaskMetrics:
    return TaskMetrics(
        uuid="u1", engine="claude", model=None, wall_time_sec=1.0, token_count=None,
        status="failure", started_at=0.0, finished_at=1.0,
        failure_class=None, stderr_path=None,
    )


def test_rehearse_check_steps_matches_verify_and_review(line):
    results = rehearse_check_steps(line.root / "issuesmith.yaml")
    by_step = {(r.step_id, r.scenario): r for r in results}
    assert set(by_step) == {
        ("verify", "pass"),
        ("verify", "fail"),
        ("review", "pass"),
        ("review", "fail"),
    }
    assert all(r.matched for r in results), [r.detail for r in results if not r.matched]


def test_rehearse_cli_exits_zero(line, capsys):
    from issuesmith.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["rehearse", "check-steps", "--config", str(line.root / "issuesmith.yaml")])
    out = capsys.readouterr().out
    assert exc.value.code == 0
    assert out.count("matched=true") == 4
