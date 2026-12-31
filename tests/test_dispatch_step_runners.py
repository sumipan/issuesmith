"""Step runners and scope handling of ``issuesmith.ops.dispatch``.

Covered here: the repair that runs first from redo attempt 2 of a step that a
check step names with ``check_of``; ``allow_paths`` taken from the current
Issue body only when its metadata is valid; a step with a ``module`` running
in Python and a step without one running its shell template, with the exit
code of each passed on.

Already protected elsewhere: a valid refresh and a forge failure in ``main``
(``tests/test_dispatch_scope_refresh.py``), the exit codes of
``map_step_result`` (``tests/test_dispatch_step_result_codes.py``) and the
re-entry guard of the repair step (``tests/test_repair_reentry.py``) and the wait
of a redo repair while the implementation role is paused
(``tests/test_dispatch_redo_repair_wait.py``).

Only process boundaries are faked. The forge is the local one under
``tmp_path`` and the step modules are small modules written under ``tmp_path``.
"""

from __future__ import annotations

import json
import textwrap

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.config import get_config, reset_config_cache
from issuesmith.ops import dispatch
from issuesmith.ops.redo_check import write_redo_section

_RECORD = textwrap.dedent(
    """\
    import json, os, pathlib
    from issuesmith.contract import Andon, StepResult

    def _record(name, data):
        probe = pathlib.Path(os.environ["PROBE_DIR"])
        (probe / name).write_text(json.dumps(data))

    def maker_run(ctx):
        _record("maker.json", {"allow_paths": ctx.allow_paths})
        return StepResult.done()

    def repair_run(ctx):
        _record(
            "repair.json",
            {"violations": ctx.repair_violation_summary, "origin": ctx.repair_step_origin},
        )
        return StepResult.done()

    def ok_run(ctx):
        _record("ok.json", {"ran": True})
        return StepResult.done(markers=["PROBE_DONE"])

    def andon_run(ctx):
        return StepResult(status="andon", andon=Andon(kind="broken", summary="probe"))
    """
)
_STEP_MODULES = {
    "maker": "def run(ctx):\n    return __import__('runner_probe_mods.record').record.maker_run(ctx)\n",
    "repair_step": "from runner_probe_mods.record import repair_run as run\n",
    "ok_step": "from runner_probe_mods.record import ok_run as run\n",
    "andon_step": "from runner_probe_mods.record import andon_run as run\n",
}
_ALLOW_GATE = textwrap.dedent(
    """\
    import json, os, pathlib
    from issuesmith.gates import GateEntry

    class _Gate:
        def check(self, body, labels):
            return []

    def _build(ctx):
        probe = pathlib.Path(os.environ["PROBE_DIR"])
        (probe / "gate.json").write_text(json.dumps(ctx.allow_paths))
        return _Gate()

    ENTRY = GateEntry(input_kind="worktree", build=_build)
    """
)


def _body(*allow_paths: str) -> str:
    items = "".join(f"  - {p}\n" for p in allow_paths)
    return f"```yaml\ntarget_repo: example/target\nbase_branch: main\nallow_paths:\n{items}```\n\n## Design\nx\n"


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    mods = tmp_path / "mods" / "runner_probe_mods"
    mods.mkdir(parents=True)
    (mods / "__init__.py").write_text("")
    (mods / "record.py").write_text(_RECORD)
    for name, text in _STEP_MODULES.items():
        (mods / f"{name}.py").write_text(text)
    (mods / "allow_gate.py").write_text(_ALLOW_GATE)
    monkeypatch.syspath_prepend(str(tmp_path / "mods"))
    probe = tmp_path / "probe"
    probe.mkdir()
    monkeypatch.setenv("PROBE_DIR", str(probe))

    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "shell_step.md").write_text("exit 7\n")

    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue" / "q.jsonl"),
        "queue_state": str(tmp_path / "queue" / "s.json"),
        "queue_lock": str(tmp_path / "queue" / "q.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "template_dir": str(templates),
    }
    data["steps"] = {
        "maker": {"module": "runner_probe_mods.maker", "requires": []},
        "maker_check": {"check_of": "maker"},
        "repair": {"module": "runner_probe_mods.repair_step"},
        "ok_step": {"module": "runner_probe_mods.ok_step", "requires": []},
        "andon_step": {"module": "runner_probe_mods.andon_step", "requires": []},
        "gate_step": {
            "module": "x.y",
            "requires": ["runner_probe_mods.allow_gate:ENTRY"],
            "input_kind": "worktree",
        },
    }
    for _phase in data.get("phases", []):
        for _name in _phase.get("steps", []):
            data["steps"].setdefault(_name, {"module": "x.y"})
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "GHDAG_REDO_ATTEMPT",
                 "GHDAG_REDO_REASON_PATH"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _probe(env, name: str) -> dict | None:
    path = env / "probe" / name
    return json.loads(path.read_text()) if path.exists() else None


def _redo(env, monkeypatch, attempt: int) -> None:
    reason = env / "reason.md"
    with reason.open("w") as fh:
        write_redo_section(
            fh,
            {
                "step": "maker_check",
                "violations": [
                    {"rule_id": "check.wrong", "message": "fix the thing", "location": "a.py"}
                ],
            },
        )
    monkeypatch.setenv("GHDAG_REDO_ATTEMPT", str(attempt))
    monkeypatch.setenv("GHDAG_REDO_REASON_PATH", str(reason))


def test_redo_attempt_two_of_a_checked_step_runs_repair_from_the_check_result(
    env, monkeypatch
):
    _redo(env, monkeypatch, 2)

    rc = dispatch.main(["maker", "issue_number=1"])

    assert rc == 0
    repair = _probe(env, "repair.json")
    assert repair is not None
    assert "check.wrong: fix the thing" in repair["violations"]
    assert repair["origin"] == "maker_check"
    assert _probe(env, "maker.json") is None


def test_first_redo_attempt_runs_the_step_itself(env, monkeypatch):
    _redo(env, monkeypatch, 1)

    rc = dispatch.main(["maker", "issue_number=1"])

    assert rc == 0
    assert _probe(env, "maker.json") is not None
    assert _probe(env, "repair.json") is None


def test_valid_issue_metadata_refreshes_allow_paths_in_the_requires_loop(env):
    issue = get_forge().issue_create("t", _body("src/new.py"))
    ctx = {"issue_number": str(issue), "allow_paths": "- src/old.py"}

    rc = dispatch.run_requires_loop(get_config().steps["gate_step"], "gate_step", ctx)

    assert rc is None
    assert _probe(env, "gate.json") == ["src/new.py"]


@pytest.mark.xfail(
    strict=True,
    reason="run_requires_loop parses allow_paths without validate_context_hook_security, "
    "so a path with a parenthesized annotation replaces the dispatch value",
)
def test_invalid_issue_metadata_keeps_dispatch_allow_paths_in_the_requires_loop(env):
    issue = get_forge().issue_create("t", _body("src/new.py (new file)"))
    ctx = {"issue_number": str(issue), "allow_paths": "- src/old.py"}

    rc = dispatch.run_requires_loop(get_config().steps["gate_step"], "gate_step", ctx)

    assert rc is None
    assert _probe(env, "gate.json") == ["src/old.py"]


def test_invalid_issue_metadata_keeps_dispatch_allow_paths_in_main(env):
    issue = get_forge().issue_create("t", _body("src/new.py (new file)"))
    allow = "- src/old.py"

    rc = dispatch.main(["maker", f"issue_number={issue}", f"allow_paths={allow}"])

    assert rc == 0
    assert _probe(env, "maker.json") == {"allow_paths": allow}


def test_step_with_a_module_runs_in_python_and_passes_on_its_exit_code(env, capsys):
    rc = dispatch.main(["ok_step", "issue_number=1"])

    assert rc == 0
    assert _probe(env, "ok.json") == {"ran": True}
    assert "PROBE_DONE" in capsys.readouterr().out


def test_python_step_that_raises_an_andon_exits_non_zero(env):
    issue = get_forge().issue_create("t", "body")

    assert dispatch.main(["andon_step", f"issue_number={issue}"]) == 1


def test_step_without_a_module_runs_its_shell_template_and_passes_on_its_exit_code(env):
    assert "shell_step" not in get_config().steps

    assert dispatch.main(["shell_step", "issue_number=1"]) == 7


def test_unknown_step_without_a_template_exits_non_zero_with_andon(env):
    issue = get_forge().issue_create("t", "body")

    rc = dispatch.main(["missing_step", f"issue_number={issue}"])

    assert rc == 1


def test_repair_base_failures_reach_the_repair_step_context(env, monkeypatch):
    seen: dict[str, str] = {}

    def fake_try(step_id, ctx):
        seen.update(ctx)
        return 0

    monkeypatch.setattr(dispatch, "_try_python_step", fake_try)
    monkeypatch.setattr(dispatch, "_repair_base_failures", lambda v, c: "t::a\nt::b")

    assert dispatch._run_repair_step([], "maker", {"issue_number": "1"}) is None
    assert seen["repair_base_failures"] == "t::a\nt::b"
    assert dispatch._context_to_step(seen).repair_base_failures == "t::a\nt::b"


def test_repair_base_failures_empty_without_junit_violations(env):
    from issuesmith.gate_registry import Violation

    v = Violation(rule_id="tests.command_failure", message="m", location="t::a", severity="fail", auto_fixable=False, fix_hint="")
    assert dispatch._repair_base_failures([v], {"worktree_path": "/nonexistent"}) == ""
    assert dispatch._repair_base_failures([], {}) == ""
