"""Rework rules, weekly totals, text report and CLI of ``issuesmith.metrics_rework``.

Rows are written with explicit timestamps in fixed ISO weeks, so no clock is used.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from ghdag.metrics import FailureClass
from issuesmith.config import IssuesmithConfig, load_config, reset_config_cache
from issuesmith.metrics_rework import compute, format_text, main

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
TARGETS = {"design.": "design-owner", "andon:": "human-loop", "template:": "repair-owner"}
TEMPLATE = "repair.md"

W1 = "2026-W10"
W2 = "2026-W11"
D1 = "2026-03-03T10:00:00+00:00"
D1B = "2026-03-04T10:00:00+00:00"
D1C = "2026-03-05T10:00:00+00:00"
D2 = "2026-03-10T10:00:00+00:00"
D2B = "2026-03-11T10:00:00+00:00"

TRANSIENT = [FailureClass.TIMEOUT, FailureClass.ENGINE_ERROR, FailureClass.QUOTA_EXHAUSTED]
F_AUDIT = FailureClass.AUTH.value
F_LLM = FailureClass.EMPTY_RESULT.value
F_SHELL = FailureClass.PROCESS_ERROR.value


@pytest.fixture
def cfg_path(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue.jsonl"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    data["steps"] = {**(data.get("steps") or {}), "done": {"module": "x.y"}}
    data["metrics"] = {
        **(data.get("metrics") or {}),
        "done_step": "done",
        "repair_templates": [TEMPLATE],
        "cause_targets": TARGETS,
    }
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    yield path
    reset_config_cache()


@pytest.fixture
def cfg(cfg_path: Path) -> IssuesmithConfig:
    return load_config(cfg_path)


def started(ts: str, issue: int, step: str, parent: str) -> dict[str, Any]:
    return {"event": "step_started", "ts": ts, "issue": issue, "step": step, "parent_uuid": parent}


def task(
    ts: str, uuid: str, parent: str | None = None, issue: int | None = None, **extra: Any
) -> dict[str, Any]:
    row: dict[str, Any] = {"timestamp": ts, "uuid": uuid, **extra}
    if parent is not None:
        row["parent_uuid"] = parent
    if issue is not None:
        row["issue"] = issue
    return row


def repair(ts: str, issue: int, step: str, parent: str, rules: list[str]) -> dict[str, Any]:
    return {
        "event": "requires_repair",
        "ts": ts,
        "issue": issue,
        "step": step,
        "parent_uuid": parent,
        "rule_ids": rules,
    }


def andon(event: str, ts: str, issue: int, step: str, parent: str, **extra: Any) -> dict[str, Any]:
    return {"event": event, "ts": ts, "issue": issue, "step": step, "parent_uuid": parent, **extra}


def write_rows(path: Path, rows: list[Any]) -> Path:
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))
    return path


def run(
    tmp_path: Path,
    cfg: IssuesmithConfig,
    rows: list[Any],
    audit: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    metrics = write_rows(tmp_path / "metrics.jsonl", rows)
    audit_path = write_rows(tmp_path / "audit.jsonl", audit) if audit is not None else None
    return compute(metrics, audit_path=audit_path, config=cfg, **kwargs)


def week(result: dict[str, Any], label: str) -> dict[str, Any]:
    return next(w for w in result["weeks"] if w["week"] == label)


def issue_rework(result: dict[str, Any], issue: int, kind: str | None = None) -> list[dict[str, Any]]:
    entry = next(i for i in result["issues"] if i["issue"] == issue)
    return [r for r in entry["rework"] if kind is None or r["kind"] == kind]


def failed_audit(uuid: str, failure: str, event: str = "task_failed") -> dict[str, Any]:
    return {"event": event, "uuid": uuid, "failure_class": failure}


def two_runs(extra: list[Any]) -> list[Any]:
    return [started(D1, 1, "design", "p1"), started(D1B, 1, "design", "p2"), *extra]


def test_rerun_repair_and_human_are_counted_per_issue_step_and_cause(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        started(D1, 1, "design", "p1"),
        started(D1B, 1, "design", "p2"),
        started(D2, 1, "design", "p3"),
        repair(D1C, 1, "build", "p2", ["design.rule"]),
        andon("andon_answered", D2B, 1, "build", "p3", kind="ask"),
    ]
    result = run(tmp_path, cfg, rows)
    kinds = sorted(r["kind"] for r in issue_rework(result, 1))
    assert kinds == ["human", "repair", "rerun", "rerun"]
    w1, w2 = week(result, W1), week(result, W2)
    assert w1["rework"] == {"rerun": 1, "repair": 1, "human": 0}
    assert w2["rework"] == {"rerun": 1, "repair": 0, "human": 1}
    assert w1["by_step"]["design"]["rerun"] == 1
    assert w1["by_step"]["build"]["repair"] == 1
    assert w2["by_step"]["build"]["human"] == 1
    assert {c["cause"] for c in w1["by_cause"]} == {"unknown", "design.rule"}
    assert {c["cause"] for c in w2["by_cause"]} == {"design.rule", "andon:ask"}


@pytest.mark.parametrize("failure", TRANSIENT)
def test_rerun_after_transient_failure_is_noise(
    tmp_path: Path, cfg: IssuesmithConfig, failure: FailureClass
) -> None:
    result = run(tmp_path, cfg, two_runs([]), audit=[failed_audit("p1", failure.value)])
    w = week(result, W1)
    assert w["noise"] == 1
    assert w["rework"]["rerun"] == 0
    assert issue_rework(result, 1) == []
    assert w["by_step"]["design"]["noise"] == 1


def test_rerun_after_other_failure_is_rework(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = run(tmp_path, cfg, two_runs([]), audit=[failed_audit("p1", F_AUDIT)])
    w = week(result, W1)
    assert w["noise"] == 0
    assert w["rework"]["rerun"] == 1


def test_repair_template_row_is_a_repair_with_template_cause(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        started(D1, 1, "build", "p1"),
        task(D1B, "t1", parent="p1", issue=1, template=f"templates/{TEMPLATE}", engine="claude"),
        task(D1B, "t2", parent="p1", issue=1, template="other.md", engine="claude"),
    ]
    result = run(tmp_path, cfg, rows)
    repairs = issue_rework(result, 1, "repair")
    assert [r["cause"] for r in repairs] == [f"template:{TEMPLATE}"]
    assert repairs[0]["step"] == "build"
    assert week(result, W1)["by_step"]["build"]["repair"] == 1


def test_repair_template_row_takes_rule_id_of_matching_requires_repair(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        started(D1, 1, "build", "p1"),
        repair(D1B, 1, "design", "p1", ["design.x"]),
        task(D1C, "t1", parent="p1", issue=1, template=TEMPLATE, engine="claude"),
    ]
    result = run(tmp_path, cfg, rows)
    repairs = issue_rework(result, 1, "repair")
    assert [r["cause"] for r in repairs] == ["design.x", "design.x"]
    assert {r["origin_step"] for r in repairs} == {"design"}
    assert not any(r["cause"].startswith("template:") for r in repairs)


def test_cause_from_first_rule_id_of_last_repair_row(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = two_runs(
        [
            repair(D1, 1, "design", "p1", ["old.rule"]),
            repair(D1B, 1, "design", "p1", ["new.rule", "second.rule"]),
            andon("andon_raised", D1B, 1, "design", "p1", kind="k"),
            task(D1B, "l1", parent="p1", status="failed", failure_class=F_LLM),
        ]
    )
    result = run(tmp_path, cfg, rows, audit=[failed_audit("p1", F_AUDIT)])
    assert [r["cause"] for r in issue_rework(result, 1, "rerun")] == ["new.rule"]


def test_cause_from_last_andon_kind_when_no_rule_ids(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = two_runs(
        [
            repair(D1, 1, "design", "p1", []),
            andon("andon_raised", D1, 1, "design", "p1", kind="first"),
            andon("andon_raised", D1B, 1, "design", "p1", kind="second"),
            task(D1B, "l1", parent="p1", status="failed", failure_class=F_LLM),
        ]
    )
    result = run(tmp_path, cfg, rows, audit=[failed_audit("p1", F_AUDIT)])
    assert [r["cause"] for r in issue_rework(result, 1, "rerun")] == ["andon:second"]


@pytest.mark.parametrize("event", ["task_failed", "task_rejected"])
def test_cause_from_audit_failure_class_before_model_call(
    tmp_path: Path, cfg: IssuesmithConfig, event: str
) -> None:
    rows = two_runs([task(D1B, "l1", parent="p1", status="failed", failure_class=F_LLM)])
    audit = [
        failed_audit("p1", F_AUDIT, event),
        {"event": "task_done", "uuid": "p1", "failure_class": F_SHELL},
    ]
    result = run(tmp_path, cfg, rows, audit=audit)
    assert [r["cause"] for r in issue_rework(result, 1, "rerun")] == [f"failure:{F_AUDIT}"]


def test_cause_from_failed_model_call_of_previous_run(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = two_runs(
        [
            task(D1, "l0", parent="p1", status="failed", failure_class=F_SHELL),
            task(D1B, "l1", parent="p1", status="failed", failure_class=F_LLM),
            task(D1B, "l2", parent="p1", status="success", failure_class=F_AUDIT),
            task(D1B, "l3", parent="other", status="failed", failure_class=F_AUDIT),
        ]
    )
    result = run(tmp_path, cfg, rows)
    assert [r["cause"] for r in issue_rework(result, 1, "rerun")] == [f"failure:{F_LLM}"]


def test_cause_is_unknown_without_any_signal(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = run(tmp_path, cfg, two_runs([]), audit=[failed_audit("other", F_AUDIT)])
    assert [r["cause"] for r in issue_rework(result, 1, "rerun")] == ["unknown"]


def test_rerun_after_success_is_attributed_to_failed_step_in_between(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        started(D1, 1, "build", "p1"),
        task(D1, "p1", status="success", engine="shell"),
        started(D1B, 1, "test", "p2"),
        started(D1C, 1, "build", "p3"),
    ]
    result = run(tmp_path, cfg, rows, audit=[failed_audit("p2", F_AUDIT)])
    (item,) = issue_rework(result, 1, "rerun")
    assert item["step"] == "build"
    assert item["origin_step"] == "test"
    assert item["cause"] == f"failure:{F_AUDIT}"


def test_rerun_after_success_without_failed_run_in_between_keeps_own_step(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        started(D1, 1, "build", "p1"),
        task(D1, "p1", status="success", engine="shell"),
        started(D1B, 1, "build", "p2"),
    ]
    result = run(tmp_path, cfg, rows)
    (item,) = issue_rework(result, 1, "rerun")
    assert item["origin_step"] == "build"
    assert item["cause"] == "unknown"


def test_since_and_issue_filter_limit_counted_rows(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = [
        started(D1, 1, "design", "a1"),
        started(D1B, 1, "design", "a2"),
        started(D2, 2, "design", "b1"),
        started(D2B, 2, "design", "b2"),
    ]
    both = run(tmp_path, cfg, rows)
    assert [i["issue"] for i in both["issues"]] == [1, 2]
    assert both["since"] is None

    later = run(tmp_path, cfg, rows, since=date(2026, 3, 9))
    assert [i["issue"] for i in later["issues"]] == [2]
    assert later["since"] == "2026-03-09"
    assert [w["week"] for w in later["weeks"]] == [W2]

    only_first = run(tmp_path, cfg, rows, issue_filter=1)
    assert [i["issue"] for i in only_first["issues"]] == [1]
    assert [w["week"] for w in only_first["weeks"]] == [W1]


def test_compute_works_without_audit_path(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = two_runs([task(D1, "p1", status="failed", failure_class=FailureClass.TIMEOUT.value)])
    metrics = write_rows(tmp_path / "metrics.jsonl", rows)
    result = compute(metrics, config=cfg)
    assert week(result, W1)["noise"] == 1


def totals_rows() -> list[Any]:
    return [
        started(D1, 1, "done", "d1"),
        task(D1B, "d1", status="success", engine="shell", cost_usd=9.0),
        started(D1, 2, "done", "d2"),
        task(D1B, "d2", status="success", engine="shell"),
        started(D1, 2, "design", "e1"),
        repair(D1B, 2, "design", "e1", ["design.x"]),
        started(D2, 3, "design", "f1"),
        task(D2B, "m1", parent="f1", issue=3, engine="claude", cost_usd=0.5),
        task(D2B, "m2", parent="f1", issue=3, engine="claude", cost_usd="0.25"),
        task(D2B, "m3", parent="f1", engine="claude", token_count=100),
        task(D2B, "m4", parent="f1", issue=3, engine="claude", token_count=50),
        task(D2B, "m5", parent="f1", issue=3, engine="shell", token_count=70),
        task(D2B, "m6", parent="f1", issue=3, engine="claude"),
        andon("andon_raised", D2, 3, "design", "f1", cause="c1", trigger="t1"),
        andon("andon_raised", D2B, 3, "design", "f1", cause="c1", trigger="t1"),
        andon("andon_raised", D2B, 3, "design", "f1", cause="c2"),
    ]


def test_done_and_first_pass_totals(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = run(tmp_path, cfg, totals_rows())
    w1, w2 = week(result, W1), week(result, W2)
    assert w1["done_issues"] == 2
    assert w1["first_pass_issues"] == 1
    assert w1["q1_first_pass_rate"] == 0.5
    assert w2["done_issues"] == 0
    assert w2["q1_first_pass_rate"] is None


def test_andon_totals_by_cause_and_trigger(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = run(tmp_path, cfg, totals_rows())
    w1, w2 = week(result, W1), week(result, W2)
    assert w1["andon_raised"] == 0
    assert w1["andon_by_cause"] == {}
    assert w2["andon_raised"] == 3
    assert w2["andon_by_cause"] == {"c1": 2, "c2": 1}
    assert w2["andon_by_trigger"] == {"t1": 2, "design": 1}


def test_cost_and_unpriced_totals_skip_shell_rows(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = run(tmp_path, cfg, totals_rows())
    w1, w2 = week(result, W1), week(result, W2)
    assert w2["cost_usd"] == pytest.approx(0.75)
    assert w2["unpriced"] == {"calls": 2, "tokens": 150}
    assert w1["cost_usd"] == 0.0
    assert w1["unpriced"] == {"calls": 0, "tokens": 0}
    assert next(i for i in result["issues"] if i["issue"] == 3)["cost_usd"] == pytest.approx(0.75)


def test_unparseable_lines_are_skipped_and_rows_without_timestamp_counted(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    rows = [
        "not json at all",
        started(D1, 1, "design", "p1"),
        "{broken",
        {"event": "step_started", "issue": 1, "step": "design", "parent_uuid": "x"},
        {"event": "step_started", "ts": "yesterday", "issue": 1, "step": "design", "parent_uuid": "y"},
        {"uuid": "u1", "timestamp": "", "parent_uuid": "p1"},
        started(D1B, 1, "design", "p2"),
    ]
    result = run(tmp_path, cfg, rows)
    assert result["skipped_rows"] == 3
    assert week(result, W1)["rework"]["rerun"] == 1


def report_result(tmp_path: Path, cfg: IssuesmithConfig) -> dict[str, Any]:
    rows = [
        started(D1, 1, "design", "p1"),
        started(D1B, 1, "design", "p2"),
        started(D1C, 1, "design", "p3"),
        repair(D1C, 1, "design", "p3", ["design.r1"]),
        andon("andon_answered", D1C, 1, "design", "p3", kind="ask"),
        started(D1, 2, "design", "q1"),
        started(D1B, 2, "design", "q2"),
        andon("andon_raised", D1B, 2, "design", "q2", cause="c1"),
        started(D2, 4, "design", "r1"),
    ]
    audit = [failed_audit("q1", FailureClass.TIMEOUT.value), failed_audit("p1", F_AUDIT)]
    return run(tmp_path, cfg, rows, audit=audit)


def test_format_text_shows_totals_causes_and_targets(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    result = report_result(tmp_path, cfg)
    w1 = week(result, W1)
    assert w1["noise"] == 1 and w1["andon_raised"] == 1
    text = format_text(result)
    assert W1 in text and W2 in text
    lines = text.splitlines()
    rework_line = next(line for line in lines if "noise" in line)
    assert re.findall(r"\d+", rework_line) == [
        str(w1["rework"]["rerun"]),
        str(w1["rework"]["repair"]),
        str(w1["rework"]["human"]),
        str(w1["noise"]),
    ]
    assert len(w1["by_cause"]) >= 3
    for entry in w1["by_cause"]:
        line = next(line for line in lines if entry["cause"] in line)
        assert str(entry["count"]) in line
        if entry["target"]:
            assert entry["target"] in line
    targets = {e["cause"]: e["target"] for e in w1["by_cause"]}
    assert targets["design.r1"] == TARGETS["design."]
    assert targets["andon:ask"] == TARGETS["andon:"]
    assert targets[f"failure:{F_AUDIT}"] is None
    assert any("c1" in line and "1" in line for line in lines)


def test_format_text_shows_na_for_week_without_done_issue(
    tmp_path: Path, cfg: IssuesmithConfig
) -> None:
    result = run(tmp_path, cfg, [started(D1, 1, "design", "p1")])
    assert week(result, W1)["q1_first_pass_rate"] is None
    assert "n/a" in format_text(result)


def test_format_text_shows_rate_when_issue_is_done(tmp_path: Path, cfg: IssuesmithConfig) -> None:
    rows = [started(D1, 1, "done", "d1"), task(D1B, "d1", status="success", engine="shell")]
    result = run(tmp_path, cfg, rows)
    text = format_text(result)
    assert "n/a" not in text
    assert "100%" in text


def test_main_prints_text_by_default_and_json_on_request(
    tmp_path: Path, cfg_path: Path, cfg: IssuesmithConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = two_runs([])
    write_rows(tmp_path / "metrics.jsonl", rows)
    expected = compute(tmp_path / "metrics.jsonl", config=cfg)

    assert main([]) == 0
    assert capsys.readouterr().out == format_text(expected)

    assert main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_main_passes_since_issue_and_audit_through(
    tmp_path: Path, cfg_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        started(D1, 1, "design", "a1"),
        started(D1B, 1, "design", "a2"),
        started(D2, 2, "design", "b1"),
        started(D2B, 2, "design", "b2"),
    ]
    write_rows(tmp_path / "metrics.jsonl", rows)
    audit = write_rows(
        tmp_path / "audit.jsonl",
        [failed_audit("a1", FailureClass.TIMEOUT.value), failed_audit("b1", FailureClass.TIMEOUT.value)],
    )

    assert main(["--json", "--since", "2026-03-09"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["since"] == "2026-03-09"
    assert [i["issue"] for i in out["issues"]] == [2]
    assert out["weeks"][0]["rework"]["rerun"] == 1

    assert main(["--json", "--issue", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [i["issue"] for i in out["issues"]] == [1]

    assert main(["--json", "--audit", str(audit)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [w["noise"] for w in out["weeks"]] == [1, 1]
    assert all(w["rework"]["rerun"] == 0 for w in out["weeks"])


def test_main_fails_when_metrics_file_is_missing(
    cfg_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) != 0
    assert main(["--json"]) != 0
    capsys.readouterr()
