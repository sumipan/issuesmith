"""Outcomes of ``issuesmith.ops.redo_check.run_check`` and the redo helpers.

Covered: a passing check, an auto-fixed violation, a repairable violation that
is sent back as a ``rejected`` reply with a redo section, a non-repairable
violation, the repair limit, oscillation, gates that raise or cannot be built,
and the redo section / environment readers.

The gates are the package's own: ``pr_scope`` on a real git worktree gives the
auto-fixable, repairable and non-repairable cases. Raising gates are a
``GateEntry`` in this module, referenced as ``module.path:ATTR``. The forge is
the local one under ``tmp_path``.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.dag import split_reply_block
from ghdag.forge import get_forge

from issuesmith import andon as andon_mod
from issuesmith import env as env_vars
from issuesmith.config import get_config, reset_config_cache
from issuesmith.gates import GateEntry
from issuesmith.ops.redo_check import (
    read_redo_env,
    read_redo_section,
    run_check,
    write_redo_section,
)

STEP = "chk"
_ALLOW = "- ok.txt"


class _Boom:
    def check(self, body, labels):
        raise RuntimeError("gate exploded")


RAISING_GATE = GateEntry(input_kind="worktree", build=lambda _ctx: _Boom())


@pytest.fixture(autouse=True)
def _clear_redo_env(monkeypatch):
    for name in (
        env_vars.REDO_ATTEMPT,
        env_vars.REDO_REASON_PATH,
        env_vars.REDO_PREVIOUS_RESULT,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GHDAG_TASK_RECORDS", raising=False)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _step(requires, *, repair_max: int = 2, accepts=()) -> dict:
    step: dict = {
        "module": "x.y",
        "check_of": "work",
        "requires": list(requires),
        "repair": {"max": repair_max},
    }
    if accepts:
        step["accepts"] = list(accepts)
    return step


@pytest.fixture
def make_env(tmp_path, monkeypatch, use_local_forge):
    """Write a config with step ``chk`` and return ``(context, issue)``."""

    def _make(requires, *, repair_max: int = 2, accepts=(), forbidden=("*.pid",)):
        data = {
            "repo": "o/a",
            "supported_repos": ["o/a"],
            "phases": [
                {"name": "p", "role": "implementation", "entry_step": "work", "handler": "develop"}
            ],
            "forbidden_pr_paths": list(forbidden),
            "paths": {"metrics": str(tmp_path / "metrics.jsonl")},
            "steps": {
                "work": {"module": "x.y"},
                STEP: _step(requires, repair_max=repair_max, accepts=accepts),
            },
        }
        cfg_path = tmp_path / "issuesmith.yaml"
        cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        monkeypatch.setenv(env_vars.CONFIG, str(cfg_path))
        use_local_forge()
        reset_config_cache()
        issue = int(get_forge().issue_create(get_config().repo, "plain body\n"))
        return issue

    return _make


@pytest.fixture
def worktree(tmp_path) -> Path:
    """Git repository on branch ``feat`` with ``origin/main`` fetched."""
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
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-b", "feat")
    return work


def _commit(work: Path, name: str) -> None:
    (work / name).write_text("x\n")
    _git(work, "add", name)
    _git(work, "commit", "-q", "-m", f"add {name}")


def _context(work: Path | None, issue: int) -> dict[str, str]:
    ctx = {
        "issue_number": str(issue),
        "base_branch": "main",
        "workflow_name": "issuesmith",
        "allow_paths": _ALLOW,
    }
    if work is not None:
        ctx["worktree_path"] = str(work)
    return ctx


def _run(capsys, issue: int, work: Path | None):
    cfg_obj = get_config().steps[STEP]
    code = run_check(STEP, cfg_obj, _context(work, issue))
    out = capsys.readouterr().out
    return code, out


def _reply(out: str):
    _, block = split_reply_block(out)
    return block


def _redo_payload(out: str, tmp_path: Path) -> dict:
    path = tmp_path / "captured.md"
    path.write_text(out, encoding="utf-8")
    payload = read_redo_section(path)
    assert payload is not None
    return payload


def _andons():
    return andon_mod.list_open(get_forge())


# 1. pass -------------------------------------------------------------------


def test_all_gates_pass(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    code, out = _run(capsys, issue, worktree)
    assert code == 0
    block = _reply(out)
    assert block.status == "ok" and block.code == "CHK_PASS"
    assert "issuesmith-redo" not in out
    assert _andons() == []


def test_step_without_gates_passes(make_env, capsys):
    issue = make_env([])
    code, out = _run(capsys, issue, None)
    assert code == 0
    block = _reply(out)
    assert block.status == "ok" and block.code == "CHK_PASS"


# 2. auto-fix ---------------------------------------------------------------


def test_untracked_forbidden_file_is_deleted_and_check_passes(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    stray = worktree / "run.pid"
    stray.write_text("1\n")
    code, out = _run(capsys, issue, worktree)
    assert code == 0
    assert not stray.exists()
    assert _reply(out).code == "CHK_PASS"
    assert _andons() == []


# 3. repairable -------------------------------------------------------------


def test_repairable_violation_is_rejected_with_redo_section(
    make_env, worktree, capsys, tmp_path
):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    code, out = _run(capsys, issue, worktree)
    assert code == 0
    block = _reply(out)
    assert block.status == "rejected"
    assert "pr_scope.out_of_allow" in block.reason
    payload = _redo_payload(out, tmp_path)
    assert payload["step"] == STEP
    assert payload["no_progress"] == 0
    (row,) = payload["violations"]
    assert row["rule_id"] == "pr_scope.out_of_allow"
    assert "stray.txt" in row["message"]
    assert row["location"] == "stray.txt"
    assert len(row["fingerprint"]) == 3
    assert _andons() == []


# 4. non-repairable ---------------------------------------------------------


def test_non_repairable_violation_raises_decision_andon(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    _commit(worktree, "run.pid")
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    assert "issuesmith-redo" not in out
    (record,) = _andons()
    assert record.kind == "decision"
    assert record.step == STEP
    assert record.summary.startswith(f"non-repairable gate violation in step {STEP}")
    assert record.facts["trigger"] == "non_repairable"


# 5. limit and oscillation --------------------------------------------------


def _previous(tmp_path, monkeypatch, violations, no_progress):
    path = tmp_path / "previous.md"
    buf = io.StringIO()
    write_redo_section(
        buf, {"step": STEP, "violations": violations, "no_progress": no_progress}
    )
    path.write_text(buf.getvalue(), encoding="utf-8")
    monkeypatch.setenv(env_vars.REDO_ATTEMPT, "2")
    monkeypatch.setenv(env_vars.REDO_PREVIOUS_RESULT, str(path))


def _other_violation():
    return [{"rule_id": "r", "message": "m", "location": "", "fingerprint": ["r", "m", "other"]}]


def test_repair_limit_raises_decision_andon(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=2)
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _previous(tmp_path, monkeypatch, _other_violation(), no_progress=1)
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    assert "issuesmith-redo" not in out
    (record,) = _andons()
    assert record.kind == "decision"
    assert record.summary.startswith("requires evaluation failed after 2 repair(s)")
    assert record.facts["trigger"] == "repair_limit"


def test_progress_below_limit_is_still_rejected(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=3)
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _previous(tmp_path, monkeypatch, _other_violation(), no_progress=1)
    code, out = _run(capsys, issue, worktree)
    assert code == 0
    assert _reply(out).status == "rejected"
    assert _redo_payload(out, tmp_path)["no_progress"] == 2
    assert _andons() == []


def test_same_violations_as_previous_result_is_oscillation(
    make_env, worktree, capsys, tmp_path, monkeypatch
):
    issue = make_env(["pr_scope"], repair_max=5)
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _, first = _run(capsys, issue, worktree)
    previous = _redo_payload(first, tmp_path)
    _previous(tmp_path, monkeypatch, previous["violations"], no_progress=0)
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    (record,) = _andons()
    assert record.kind == "decision"
    assert record.summary.startswith("repair oscillation detected")
    assert record.facts["trigger"] == "repair_oscillation"
    assert record.rule_id == "repair.oscillation"
    assert record.facts["rule_ids"] == ["pr_scope.out_of_allow"]


def test_previous_subset_of_current_is_oscillation(
    make_env, worktree, capsys, tmp_path, monkeypatch
):
    issue = make_env(["pr_scope"], repair_max=5)
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _, first = _run(capsys, issue, worktree)
    previous = _redo_payload(first, tmp_path)["violations"]
    _commit(worktree, "stray2.txt")
    _previous(tmp_path, monkeypatch, previous, no_progress=0)
    code, _ = _run(capsys, issue, worktree)
    assert code == 1
    (record,) = _andons()
    assert record.summary.startswith("repair oscillation detected")


# 6. broken gates -----------------------------------------------------------


def test_raising_gate_raises_broken_andon(make_env, worktree, capsys):
    issue = make_env([f"{__name__}:RAISING_GATE"])
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    assert "issuesmith-redo" not in out
    (record,) = _andons()
    assert record.kind == "broken"
    assert "gate exploded" in record.summary
    assert "RuntimeError" in record.summary
    assert record.facts["trigger"] == "gate_error"


def test_unbuildable_gate_raises_broken_andon(make_env, capsys):
    issue = make_env(["pr_scope"])
    code, _ = _run(capsys, issue, None)
    assert code == 1
    (record,) = _andons()
    assert record.kind == "broken"
    assert record.summary.startswith(f"gate could not be built in step {STEP}")


# 7. redo section and environment -------------------------------------------


def test_redo_section_round_trip(tmp_path):
    payload = {"step": "s", "violations": [{"rule_id": "a", "message": "é"}], "no_progress": 2}
    path = tmp_path / "result.md"
    buf = io.StringIO()
    buf.write("prefix text\n")
    write_redo_section(buf, payload)
    buf.write("\ntrailing\n")
    path.write_text(buf.getvalue(), encoding="utf-8")
    assert read_redo_section(path) == payload


def test_write_redo_section_flushes_sink():
    class Sink:
        def __init__(self):
            self.text = ""
            self.flushed = False

        def write(self, text):
            self.text += text

        def flush(self):
            self.flushed = True

    sink = Sink()
    write_redo_section(sink, {"a": 1})
    assert sink.flushed
    assert json.loads(sink.text.split("\n")[2]) == {"a": 1}


def test_read_redo_section_missing_file(tmp_path):
    assert read_redo_section(tmp_path / "absent.md") is None


def test_read_redo_section_without_section(tmp_path):
    path = tmp_path / "plain.md"
    path.write_text("nothing here\n```json\n{}\n```\n", encoding="utf-8")
    assert read_redo_section(path) is None


def test_read_redo_section_broken_json(tmp_path):
    path = tmp_path / "broken.md"
    path.write_text("```issuesmith-redo\n{not json\n```\n", encoding="utf-8")
    assert read_redo_section(path) is None


def test_read_redo_section_unclosed_fence(tmp_path):
    path = tmp_path / "open.md"
    path.write_text("```issuesmith-redo\n{}\n", encoding="utf-8")
    assert read_redo_section(path) is None


def test_write_redo_section_rejects_sink_without_write():
    with pytest.raises(TypeError):
        write_redo_section(object(), {"a": 1})


def test_read_redo_env_without_attempt_is_none():
    assert read_redo_env() is None


def test_read_redo_env_reads_attempt_and_paths(monkeypatch, tmp_path):
    monkeypatch.setenv(env_vars.REDO_ATTEMPT, "3")
    monkeypatch.setenv(env_vars.REDO_REASON_PATH, str(tmp_path / "reason.md"))
    monkeypatch.setenv(env_vars.REDO_PREVIOUS_RESULT, str(tmp_path / "prev.md"))
    redo = read_redo_env()
    assert redo is not None
    assert redo.attempt == 3
    assert redo.reason_path == tmp_path / "reason.md"
    assert redo.previous_result == tmp_path / "prev.md"


def test_read_redo_env_paths_are_optional(monkeypatch):
    monkeypatch.setenv(env_vars.REDO_ATTEMPT, "1")
    redo = read_redo_env()
    assert redo is not None
    assert redo.reason_path is None and redo.previous_result is None
    assert read_redo_env({env_vars.REDO_ATTEMPT: "4"}).attempt == 4


# 8. recorded findings --------------------------------------------------------


def _findings_dir():
    return get_config().paths.exec_jsonl.parent / "resume-findings"


def _record_file(issue):
    return _findings_dir() / str(issue) / f"{STEP}.json"


def test_rejection_records_findings(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _run(capsys, issue, worktree)
    record = json.loads(_record_file(issue).read_text())
    assert record["check"] == STEP and record["check_of"] == "work"
    assert record["head"]
    assert record["findings"][0]["rule_id"] == "pr_scope.out_of_allow"


def test_repair_limit_records_findings(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=2)
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _previous(tmp_path, monkeypatch, _other_violation(), no_progress=1)
    code, _ = _run(capsys, issue, worktree)
    assert code == 1
    assert json.loads(_record_file(issue).read_text())["findings"]


def test_pass_deletes_the_record(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    _run(capsys, issue, worktree)
    assert _record_file(issue).exists()
    (worktree / "stray.txt").unlink()
    _git(worktree, "rm", "-q", "--cached", "stray.txt")
    _git(worktree, "commit", "-q", "-m", "drop stray")
    code, out = _run(capsys, issue, worktree)
    assert _reply(out).status == "ok"
    assert not _record_file(issue).exists()


def test_record_findings_false_writes_nothing(make_env, worktree, capsys):
    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")
    run_check(STEP, get_config().steps[STEP], _context(worktree, issue), record_findings=False)
    assert not _findings_dir().exists()


# 9. bookkeeping shared with the in-step loop ---------------------------------


def _metrics_events(tmp_path: Path) -> list[str]:
    path = tmp_path / "metrics.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["event"] for line in path.read_text().splitlines() if line]


def _previous_payload(tmp_path, monkeypatch, payload):
    path = tmp_path / "previous.md"
    buf = io.StringIO()
    write_redo_section(buf, payload)
    path.write_text(buf.getvalue(), encoding="utf-8")
    monkeypatch.setenv(env_vars.REDO_ATTEMPT, "2")
    monkeypatch.setenv(env_vars.REDO_PREVIOUS_RESULT, str(path))


def _stray_branch(worktree):
    _commit(worktree, "ok.txt")
    _commit(worktree, "stray.txt")


def test_rejection_payload_carries_loop_state(make_env, worktree, capsys, tmp_path):
    issue = make_env(["pr_scope"])
    _stray_branch(worktree)
    _, out = _run(capsys, issue, worktree)
    payload = _redo_payload(out, tmp_path)
    assert payload["repairs"] == 1
    assert payload["initial_blocking"] == 1
    assert payload["history"] == []
    assert payload["previous_findings"] == ""
    assert payload["lease"] is None


def test_second_rejection_extends_payload(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=5)
    _stray_branch(worktree)
    _previous_payload(
        tmp_path,
        monkeypatch,
        {
            "step": STEP,
            "violations": _other_violation(),
            "no_progress": 0,
            "repairs": 1,
            "initial_blocking": 3,
            "history": [],
            "previous_findings": "- earlier",
        },
    )
    _, out = _run(capsys, issue, worktree)
    payload = _redo_payload(out, tmp_path)
    assert payload["repairs"] == 2
    assert payload["initial_blocking"] == 3
    assert payload["history"] == [[["r", "m", "other"]]]
    assert payload["previous_findings"] == "- earlier"


def test_no_progress_limit_matches_in_step_loop(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=2)
    _stray_branch(worktree)
    _previous_payload(
        tmp_path,
        monkeypatch,
        {"step": STEP, "violations": _other_violation(), "no_progress": 1, "repairs": 1},
    )
    code, _ = _run(capsys, issue, worktree)
    assert code == 1
    (record,) = _andons()
    assert record.facts["trigger"] == "repair_limit"
    assert record.facts["no_progress"] == 2


def test_safety_limit_raises_repair_limit(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=2)
    _stray_branch(worktree)
    _previous_payload(
        tmp_path,
        monkeypatch,
        {
            "step": STEP,
            "violations": _other_violation(),
            "no_progress": 0,
            "repairs": 3,
            "initial_blocking": 1,
        },
    )
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    assert "issuesmith-redo" not in out
    (record,) = _andons()
    assert record.facts["trigger"] == "repair_limit"
    assert record.facts["repairs"] == 3
    assert record.summary.startswith(f"requires evaluation failed after 1 repair(s) in step {STEP}")


def test_below_safety_limit_is_rejected(make_env, worktree, capsys, tmp_path, monkeypatch):
    issue = make_env(["pr_scope"], repair_max=2)
    _stray_branch(worktree)
    _previous_payload(
        tmp_path,
        monkeypatch,
        {
            "step": STEP,
            "violations": _other_violation(),
            "no_progress": 0,
            "repairs": 2,
            "initial_blocking": 1,
        },
    )
    code, out = _run(capsys, issue, worktree)
    assert code == 0
    assert _reply(out).status == "rejected"


def test_current_containing_an_earlier_set_is_oscillation(
    make_env, worktree, capsys, tmp_path, monkeypatch
):
    issue = make_env(["pr_scope"], repair_max=9)
    _stray_branch(worktree)
    _, first = _run(capsys, issue, worktree)
    earlier = [row["fingerprint"] for row in _redo_payload(first, tmp_path)["violations"]]
    _previous_payload(
        tmp_path,
        monkeypatch,
        {
            "step": STEP,
            "violations": _other_violation(),
            "no_progress": 0,
            "repairs": 2,
            "initial_blocking": 1,
            "history": [earlier],
        },
    )
    code, out = _run(capsys, issue, worktree)
    assert code == 1
    assert "issuesmith-redo" not in out
    (record,) = _andons()
    assert record.facts["trigger"] == "repair_oscillation"


def test_rejection_and_pass_record_metrics(make_env, worktree, capsys, tmp_path):
    issue = make_env(["pr_scope"])
    _stray_branch(worktree)
    _run(capsys, issue, worktree)
    assert _metrics_events(tmp_path) == ["requires_repair"]
    _git(worktree, "rm", "-q", "stray.txt")
    _git(worktree, "commit", "-q", "-m", "drop stray")
    _run(capsys, issue, worktree)
    assert _metrics_events(tmp_path) == ["requires_repair", "requires_check"]


def test_record_findings_false_writes_no_metrics(make_env, worktree, capsys, tmp_path):
    issue = make_env(["pr_scope"])
    _stray_branch(worktree)
    run_check(STEP, get_config().steps[STEP], _context(worktree, issue), record_findings=False)
    assert _metrics_events(tmp_path) == []
    _git(worktree, "rm", "-q", "stray.txt")
    _git(worktree, "commit", "-q", "-m", "drop stray")
    run_check(STEP, get_config().steps[STEP], _context(worktree, issue), record_findings=False)
    assert _metrics_events(tmp_path) == []


def test_previous_findings_reach_the_gates_on_a_redo(
    make_env, worktree, capsys, tmp_path, monkeypatch
):
    from issuesmith.ops import dispatch

    issue = make_env(["pr_scope"])
    _commit(worktree, "ok.txt")
    seen: list[str] = []
    real = dispatch.build_requires_gates

    def _spy(gate_ids, context, step_id):
        seen.append(context.get("previous_findings", ""))
        return real(gate_ids, context, step_id)

    monkeypatch.setattr(dispatch, "build_requires_gates", _spy)
    _previous_payload(
        tmp_path,
        monkeypatch,
        {"step": STEP, "violations": [], "no_progress": 0, "previous_findings": "- fix x"},
    )
    _run(capsys, issue, worktree)
    assert seen == ["- fix x"]


# 9. the tree changes during an auto-fix ------------------------------------

_PY = sys.executable


def _declare_checks(work: Path, checks: dict) -> None:
    """Commit ``.issuesmith/checks.yaml`` and ``tracked.txt`` on main, then rebuild ``feat``."""
    _git(work, "checkout", "-q", "main")
    (work / ".issuesmith").mkdir(exist_ok=True)
    (work / ".issuesmith" / "checks.yaml").write_text(yaml.safe_dump(checks))
    (work / "tracked.txt").write_text("base\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "declare checks")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-B", "feat", "main")


def _push_base_commit(work: Path, tmp_path: Path, name: str) -> None:
    """Push a new commit adding ``name`` to origin/main so that ``feat`` is behind."""
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", "main", str(tmp_path / "origin.git"), str(other))
    _git(other, "config", "user.email", "t@example.invalid")
    _git(other, "config", "user.name", "t")
    (other / name).write_text("x\n")
    _git(other, "add", name)
    _git(other, "commit", "-q", "-m", f"base adds {name}")
    _git(other, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", "origin")


def _fails_when_broken() -> str:
    return "import os, sys; sys.exit(1 if os.path.exists('broken.txt') else 0)"


def _count_lines(path: Path) -> int:
    return len(path.read_text().split()) if path.exists() else 0


def _behind_setup(make_env, worktree, tmp_path, checks, requires, accepts=()):
    _declare_checks(worktree, checks)
    _commit(worktree, "ok.txt")
    _push_base_commit(worktree, tmp_path, "broken.txt")
    return make_env(requires, accepts=accepts)


def test_rebase_that_breaks_tests_is_rejected(make_env, worktree, capsys, tmp_path):
    checks = {"test": {"command": [_PY, "-c", _fails_when_broken()]}}
    issue = _behind_setup(make_env, worktree, tmp_path, checks, ["base_freshness", "tests"])

    _, out = _run(capsys, issue, worktree)

    reply = _reply(out)
    assert reply.status == "rejected"
    assert "tests.command_failure" in reply.reason
    assert "CHK_PASS" not in out
    assert (worktree / "broken.txt").exists()
    assert "base adds broken.txt" in subprocess.run(
        ["git", "log", "--format=%s"], cwd=worktree, capture_output=True, text=True
    ).stdout


def test_rebase_reruns_tests_on_the_rebased_tree(make_env, worktree, capsys, tmp_path):
    counter = tmp_path / "tests.count"
    cmd = f"open({str(counter)!r}, 'a').write('x\\n')"
    checks = {"test": {"command": [_PY, "-c", cmd]}}
    issue = _behind_setup(make_env, worktree, tmp_path, checks, ["base_freshness", "tests"])

    _, out = _run(capsys, issue, worktree)

    assert _reply(out).code == "CHK_PASS"
    assert _count_lines(counter) == 2
    assert (worktree / "broken.txt").exists()


def test_fix_in_accepts_phase_restarts_requires(make_env, worktree, capsys, tmp_path):
    checks = {"test": {"command": [_PY, "-c", _fails_when_broken()]}}
    issue = _behind_setup(
        make_env, worktree, tmp_path, checks, ["tests"], accepts=["base_freshness"]
    )

    _, out = _run(capsys, issue, worktree)

    assert "CHK_PASS" not in out
    reply = _reply(out)
    assert reply.status == "rejected"
    assert "tests.command_failure" in reply.reason


def test_auto_fix_rounds_are_capped_across_restarts(make_env, worktree, capsys, tmp_path):
    from issuesmith.ops.dispatch import MAX_AUTO_FIX_ROUNDS

    counter = tmp_path / "fix.count"
    fix = (
        f"open({str(counter)!r}, 'a').write('x\\n'); "
        "open('tracked.txt', 'a').write('fix\\n')"
    )
    checks = {
        "lint": {
            "command": [_PY, "-c", "import sys; sys.exit(1)"],
            "fix_command": [_PY, "-c", fix],
        }
    }
    _declare_checks(worktree, checks)
    issue = make_env(["lint"])

    _, out = _run(capsys, issue, worktree)

    assert _count_lines(counter) == MAX_AUTO_FIX_ROUNDS
    reply = _reply(out)
    assert reply.status == "rejected"
    assert "lint.command_failure" in reply.reason
