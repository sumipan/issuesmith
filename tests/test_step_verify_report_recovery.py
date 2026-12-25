"""Behaviour tests for ``issuesmith.step_verify``: report, recovery, oscillation, limits, metrics.

Expected headings, columns and limits are read from the loaded config and language pack.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import step_verify
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import get_config, reset_config_cache
from issuesmith.gate_registry import Violation

OSC = "step_verify.oscillation_detected"
MISPLACED = "milestone_consistency.sub_plan_misplaced"


def _write_config(tmp_path: Path, where: Path | None = None, **extra) -> Path:
    data = {
        "repo": "example/repo",
        "supported_repos": ["example/repo"],
        "milestone_label": "scope:milestone",
        "milestone_chain": {"enabled": True},
        "steps": {
            "design": {"module": "issuesmith.lines.develop.design", "verify": "design_doc"},
            "split": {"module": "issuesmith.lines.develop.split"},
        },
        "phases": [
            {"name": "design", "role": "design", "entry_step": "design", "handler": "design"},
            {"name": "split", "role": "implementation", "entry_step": "split",
             "handler": "split", "steps": ["split"], "preconditions": ["design-done", "scope:milestone"]},
        ],
        "paths": {
            "metrics": str(tmp_path / "jobs/metrics.jsonl"),
            "queue": str(tmp_path / "jobs/queue.jsonl"),
            "queue_state": str(tmp_path / "jobs/state.json"),
            "queue_lock": str(tmp_path / "jobs/queue.lock"),
            "exec_jsonl": str(tmp_path / "jobs/exec.jsonl"),
            "done_dir": str(tmp_path / "jobs/done"),
            "external_dir": str(tmp_path / "external"),
        },
        **extra,
    }
    path = (where or tmp_path) / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_config(tmp_path)))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path




def _sec(name: str) -> str:
    return get_config().sections[name]


def _change_table(*rows: tuple[str, str, str]) -> str:
    cols = get_config().language.change_table_columns
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += [f"| {repo} | {path} | {kind} | d |" for repo, path, kind in rows]
    return "\n".join(lines)


def _plan_table() -> str:
    cols = get_config().language.sub_plan_columns
    return "\n".join(
        [
            "| " + " | ".join(cols) + " |",
            "|" + "---|" * len(cols),
            "| 1 | First | example/repo | content | none |",
        ]
    )


def _ac(contract: dict | None = None) -> str:
    text = yaml.safe_dump(contract or {"paths_must_exist": ["a.py"]})
    return f"## {_sec('acceptance_criteria')}\n\n- [ ] works\n\n```yaml\n{text}```\n"


def _meta(**extra) -> str:
    return "```yaml\n" + yaml.safe_dump({"target_repo": "example/repo", "allow_paths": ["a.py"], **extra}) + "```\n\n"


def _body(*, plan_in_design: bool = False, contract=None, rows=()) -> str:
    parts = [_meta(), f"## {_sec('background')}\n\nWhy.\n"]
    design = f"## {_sec('design')}\n\nHow.\n"
    if plan_in_design:
        design += f"\n### {_sec('sub_plan')}\n\n{_plan_table()}\n"
    parts.append(design)
    parts.append(f"## {_sec('changed_files')}\n\n{_change_table(*rows or [('example/repo', 'a.py', 'new')])}\n")
    parts.append(_ac(contract))
    return "\n".join(parts)


def _failing(**kw) -> str:
    """A body that design_lint rejects: a placeholder word, and a target repo that is not supported."""
    return _body(**kw).replace("How.", "TBD").replace("target_repo: example/repo", "target_repo: other/repo")


def _issue(body: str, labels=None) -> int:
    return get_forge().issue_create("t", body, labels=labels)


def _body_of(n: int) -> str:
    return get_forge().issue_get(n, fields=["body"])["body"]


def _write(tmp_path, name, text) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _metric_rows(tmp_path) -> list[dict]:
    path = Path(get_config().paths.metrics)
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in rows if r.get("event") == "verify_check"]


def _viol(rule_id: str, **kw) -> Violation:
    return Violation(rule_id=rule_id, severity="fail", message=kw.pop("message", "m"),
                     location=None, auto_fixable=False, fix_hint=kw.pop("fix_hint", None))


# 1-2. report ---------------------------------------------------------------


def test_body_file_with_violations_prints_report_and_returns_1(tmp_path, capsys):
    f = _write(tmp_path, "b.md", _failing())
    expected = step_verify.collect_violations(_failing(), [])
    assert expected

    assert step_verify.main("design", ["--body-file", f]) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "VERIFY_FAILED_CHECKS: " + " ".join(v.rule_id for v in expected)
    for v in expected:
        assert f"## {v.rule_id}" in lines
        assert v.message in lines
        if v.fix_hint:
            i = lines.index(f"## {v.rule_id}")
            assert lines[lines.index("FIX_HINT:", i) + 1] == v.fix_hint


def test_format_report_omits_fix_hint_section_when_there_is_no_hint():
    out = step_verify.format_report([_viol("x.a", message="msg a"), _viol("x.b", fix_hint="do b")])
    assert out.splitlines()[0] == "VERIFY_FAILED_CHECKS: x.a x.b"
    assert "## x.a\nmsg a\n\n## x.b\nm\nFIX_HINT:\ndo b" in out
    assert out.count("FIX_HINT:") == 1
    assert "FIX_HINT:\ndo b" in out


def test_body_file_json_report_has_step_issue_violations_and_limits(tmp_path, capsys):
    f = _write(tmp_path, "b.md", _failing())
    assert step_verify.main("design", ["7", "--body-file", f, "--json"]) == 1
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1
    payload = json.loads(out)
    assert set(payload) == {"step", "issue", "violations", "limits"}
    assert payload["step"] == "design"
    assert payload["issue"] == 7
    assert payload["violations"]
    assert payload["limits"] == step_verify.effective_limits(_failing())


def test_clean_body_prints_none_and_returns_0(tmp_path, capsys):
    body = _body()
    assert step_verify.collect_violations(body, []) == []
    assert step_verify.main("design", ["--body-file", _write(tmp_path, "b.md", body)]) == 0
    assert capsys.readouterr().out == "VERIFY_FAILED_CHECKS: (none)\n"
    assert step_verify.format_report([]) == "VERIFY_FAILED_CHECKS: (none)\n"


def test_unknown_step_is_rejected_with_exit_code_2(capsys):
    assert step_verify.main("nope", []) == 2
    assert "steps.nope.verify is not declared" in capsys.readouterr().err


def test_labels_file_supplies_labels_to_the_gates(tmp_path):
    body = _body(plan_in_design=True)
    label = get_config().milestone_label
    assert label
    f = _write(tmp_path, "b.md", body)
    labels = _write(tmp_path, "l.txt", f"{label}\n\n")
    ids_with = {v.rule_id for v in step_verify.collect_violations(body, [label])}
    assert step_verify.main("design", ["--body-file", f, "--labels-file", labels]) == (1 if ids_with else 0)


# 3-4. deterministic recovery ----------------------------------------------


def _milestone_section(body: str) -> str:
    from issuesmith.body_editor import get_section

    return get_section(body, _sec("milestone")) or ""


def test_recovery_moves_sub_plan_under_milestone_and_persists_it():
    body = _body(plan_in_design=True)
    n = _issue(body)
    assert MISPLACED in {v.rule_id for v in step_verify.collect_violations(body, [])}

    result = step_verify.apply_deterministic_recovery(get_forge(), n, body, [])

    assert MISPLACED in result.applied
    assert f"### {_sec('sub_plan')}" in _milestone_section(result.body)
    assert f"### {_sec('sub_plan')}" not in result.body.split(f"## {_sec('milestone')}")[0]
    assert _body_of(n) == result.body != body


@pytest.mark.parametrize("kwargs", [{"dry_run": True}, {"persist": False}])
def test_recovery_leaves_issue_body_unchanged_when_not_persisting(kwargs):
    body = _body(plan_in_design=True)
    n = _issue(body)
    result = step_verify.apply_deterministic_recovery(get_forge(), n, body, [], **kwargs)
    assert MISPLACED in result.applied
    assert _body_of(n) == body


def test_main_dry_run_reports_applied_fix_without_writing(capsys):
    body = _body(plan_in_design=True)
    n = _issue(body)
    step_verify.main("design", [str(n), "--dry-run"])
    assert f"DETERMINISTIC_APPLIED: {MISPLACED}" in capsys.readouterr().out
    assert _body_of(n) == body


def test_main_without_apply_deterministic_does_not_fix_the_body(capsys):
    body = _body(plan_in_design=True)
    n = _issue(body)
    assert step_verify.main("design", [str(n), "--no-apply-deterministic"]) == 1
    out = capsys.readouterr().out
    assert "DETERMINISTIC_APPLIED" not in out and "VERIFY_RECOVERY" not in out
    assert MISPLACED in out
    assert _body_of(n) == body


def test_unresolved_recovery_names_remaining_rules_and_llm_violations():
    body = _failing()
    n = _issue(body)
    before = {v.rule_id for v in step_verify.collect_violations(body, [], issue_number=n)}
    assert before

    result = step_verify.apply_deterministic_recovery(get_forge(), n, body, [])

    assert not result.can_done
    assert result.applied == ()
    assert result.unresolved_reason
    for rid in sorted(before):
        assert rid in result.unresolved_reason
    assert result.llm_violations
    assert all(not v.auto_fixable for v in result.llm_violations)
    assert {v.rule_id for v in result.remaining} == before


def test_recovery_reports_new_rule_ids_when_a_fix_leaves_different_failures():
    body = _failing(plan_in_design=True)
    n = _issue(body)
    result = step_verify.apply_deterministic_recovery(get_forge(), n, body, [])
    assert MISPLACED in result.applied
    assert not result.can_done
    assert MISPLACED not in {v.rule_id for v in result.remaining}
    assert result.unresolved_reason


def test_main_prints_unresolved_recovery_with_reason(capsys):
    n = _issue(_failing())
    assert step_verify.main("design", [str(n)]) == 1
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "VERIFY_RECOVERY: UNRESOLVED" in lines
    assert any(line.startswith("REASON: ") for line in lines)
    assert "VERIFY_RECOVERY: DONE" not in lines
    assert any(line.startswith("VERIFY_FAILED_CHECKS: ") and "(none)" not in line for line in lines)


def test_main_prints_done_for_clean_issue(capsys):
    n = _issue(_body())
    assert step_verify.main("design", [str(n)]) == 0
    out = capsys.readouterr().out
    assert "VERIFY_RECOVERY: DONE" in out
    assert "VERIFY_FAILED_CHECKS: (none)" in out


# 5. oscillation ------------------------------------------------------------


def test_oscillation_flags_rule_that_grew_since_previous_report():
    prev = "VERIFY_FAILED_CHECKS: a.x b.y\n"
    v = step_verify.detect_oscillation([_viol("a.x"), _viol("a.x"), _viol("b.y")], prev)
    assert v is not None
    assert v.rule_id == OSC
    assert "a.x" in v.message and "b.y" not in v.message
    assert v.severity == "fail"


def test_oscillation_flags_new_rule_absent_from_previous_report():
    v = step_verify.detect_oscillation([_viol("c.z")], "VERIFY_FAILED_CHECKS: (none)\n")
    assert v is not None and "c.z" in v.message


def test_no_oscillation_when_no_count_grew():
    prev = "noise\nVERIFY_FAILED_CHECKS: a.x a.x b.y\n"
    assert step_verify.detect_oscillation([_viol("a.x"), _viol("b.y")], prev) is None
    assert step_verify.detect_oscillation([], prev) is None


def test_main_prev_report_file_adds_oscillation_violation(tmp_path, capsys):
    f = _write(tmp_path, "b.md", _failing())
    prev = _write(tmp_path, "prev.md", "VERIFY_FAILED_CHECKS: (none)\n")
    assert step_verify.main("design", ["--body-file", f, "--prev-report", prev]) == 1
    out = capsys.readouterr().out
    assert OSC in out.splitlines()[0].split()
    assert f"## {OSC}" in out


def test_main_prev_report_from_stdin(tmp_path, capsys, monkeypatch):
    import io

    f = _write(tmp_path, "b.md", _failing())
    ids = " ".join(v.rule_id for v in step_verify.collect_violations(_failing(), []))
    monkeypatch.setattr("sys.stdin", io.StringIO(f"VERIFY_FAILED_CHECKS: {ids}\n"))
    step_verify.main("design", ["--body-file", f, "--prev-report", "-"])
    assert OSC not in capsys.readouterr().out


def test_issue_verify_with_prev_report_adds_oscillation(tmp_path, capsys):
    n = _issue(_failing())
    prev = _write(tmp_path, "prev.md", "VERIFY_FAILED_CHECKS: (none)\n")
    step_verify.main("design", [str(n), "--prev-report", prev])
    assert f"## {OSC}" in capsys.readouterr().out


# 6. assumed labels ---------------------------------------------------------


def test_assumed_labels_adds_milestone_label_for_split_plan_without_label():
    label = get_config().milestone_label
    assert label
    assert step_verify.assumed_labels(_body(plan_in_design=True), []) == [label]
    assert step_verify.assumed_labels(_body(plan_in_design=True), ["x"]) == ["x", label]


def test_assumed_labels_unchanged_without_split_plan_or_with_label_present():
    label = get_config().milestone_label
    assert step_verify.assumed_labels(_body(), ["x"]) == ["x"]
    assert step_verify.assumed_labels(_body(plan_in_design=True), [label]) == [label]


# 7. paths_must_not_exist ---------------------------------------------------


@pytest.fixture
def repo_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / "old.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "old.py"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    cfg = _write_config(tmp_path, root, host_is_repo_checkout=True)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    assert get_config().root == root.resolve()
    return root


def _pme_body(path: str, *rows) -> str:
    return _body(contract={"paths_must_not_exist": [path]}, rows=rows or [("example/repo", "a.py", "new")])


def test_tracked_path_without_delete_row_is_reported(repo_root):
    v = step_verify.check_paths_must_not_exist_validity(_pme_body("old.py"), [])
    assert [x.rule_id for x in v] == ["scope_coupling.paths_must_not_exist_unjustified"]
    assert v[0].location == "old.py"
    assert "old.py" in v[0].message


def test_delete_row_or_untracked_path_is_not_reported(repo_root):
    deleting = _pme_body("old.py", ("example/repo", "old.py", "delete"))
    assert step_verify.check_paths_must_not_exist_validity(deleting, []) == []
    assert step_verify.check_paths_must_not_exist_validity(_pme_body("never.py"), []) == []


def test_paths_must_not_exist_violation_reaches_the_verify_report(repo_root, tmp_path, capsys):
    f = _write(tmp_path, "b.md", _pme_body("old.py"))
    assert step_verify.main("design", ["--body-file", f]) == 1
    assert "paths_must_not_exist lists `old.py`" in capsys.readouterr().out


def test_unparseable_metadata_yields_no_paths_violations():
    assert step_verify.check_paths_must_not_exist_validity("no metadata here", []) == []


# 8. limits -----------------------------------------------------------------


def test_effective_limits_default_to_configured_values():
    cfg = get_config()
    limits = step_verify.effective_limits("no metadata")
    gate = cfg.scope_gate
    assert limits["scope_gate"] == {
        "enabled": gate.enabled,
        "max_files": gate.max_files,
        "max_lines": gate.max_lines,
        "hard_max_files": gate.hard_max_files,
    }
    assert limits["scope_size"] == {
        "max_files": cfg.scope_size.max_files,
        "max_concerns": cfg.scope_size.max_concerns,
    }


def test_metadata_scope_gate_overrides_only_the_keys_it_sets():
    cfg = get_config()
    base = step_verify.effective_limits("")
    body = "```yaml\nscope_gate:\n  max_files: 99\n  enabled: false\n```\n"
    limits = step_verify.effective_limits(body)
    assert limits["scope_gate"]["max_files"] == 99 != cfg.scope_gate.max_files
    assert limits["scope_gate"]["enabled"] is False
    assert limits["scope_gate"]["max_lines"] == base["scope_gate"]["max_lines"]
    assert limits["scope_gate"]["hard_max_files"] == base["scope_gate"]["hard_max_files"]
    assert limits["scope_size"] == base["scope_size"]


# 9. metrics ----------------------------------------------------------------


def test_verify_appends_one_metrics_row_with_rule_ids(tmp_path):
    body = _failing()
    n = _issue(body)
    step_verify.main("design", [str(n)])
    rows = _metric_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["issue"] == n
    assert rows[0]["step"] == "design"
    expected = {v.rule_id for v in step_verify.collect_violations(body, [], issue_number=n)}
    assert rows[0]["rule_ids"] and set(rows[0]["rule_ids"]) == expected


def test_dry_run_and_body_file_append_no_metrics_row(tmp_path):
    n = _issue(_failing())
    step_verify.main("design", [str(n), "--dry-run"])
    step_verify.main("design", ["--body-file", _write(tmp_path, "b.md", _failing())])
    assert _metric_rows(tmp_path) == []


# 10. argument errors -------------------------------------------------------


@pytest.mark.parametrize(
    "code, argv",
    [
        ("INVALID_VALUE", ["1", "--labels-file", "x"]),
        ("INVALID_VALUE", ["1", "--json"]),
        ("INVALID_VALUE", ["--body-file", "{body}", "--dry-run"]),
        ("NOT_FOUND", ["--body-file", "{missing}"]),
        ("MISSING_ARGUMENT", []),
    ],
)
def test_bad_argument_combinations_end_with_the_coded_exit(tmp_path, code, argv):
    body = _write(tmp_path, "b.md", "x")
    argv = [a.format(body=body, missing=str(tmp_path / "gone.md")) for a in argv]
    try:
        result = step_verify.main("design", argv)
    except SystemExit as exc:
        result = exc.code
    assert result == ERROR_EXIT[code]
