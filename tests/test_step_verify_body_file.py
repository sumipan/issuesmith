"""Tests for verify --body-file (#10375)."""

from __future__ import annotations

import json
import sys
from io import StringIO

import pytest
import yaml

from issuesmith import cli
from issuesmith.config import reset_config_cache
from issuesmith.step_verify import collect_violations, main
from tests import legacy_text as lt

_VALID_BODY = (
    "```yaml\n"
    "target_repo: sumipan/issuesmith\n"
    "base_branch: main\n"
    "allow_paths:\n"
    '  - "**"\n'
    "scope_gate:\n"
    "  enabled: false\n"
    "```\n\n"
    "## Overview\nclean body\n"
)


def _base_config(**extra) -> dict:
    cfg = {
        "repo": "sumipan/issuesmith",
        "scope_gate": {"enabled": False},
        "steps": {"b1": {"verify": "design_doc"}},
    }
    cfg.update(extra)
    return cfg


@pytest.fixture(autouse=True)
def _clear_config():
    reset_config_cache()
    yield
    reset_config_cache()


def _write_config(tmp_path, monkeypatch, payload: dict) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _change_table_body(allow_paths: list[str], rows: list[tuple[str, str]]) -> str:
    header = (
        f"| {lt.REPOSITORY} | {lt.FILE_PATH} | {lt.CHANGE_TYPE} | {lt.DESCRIPTION} |"
    )
    table = "\n".join(
        f"| `sumipan/issuesmith` | `{path}` | {kind} | note |" for path, kind in rows
    )
    paths_yaml = "\n".join(f"  - {p}" for p in allow_paths)
    return (
        "```yaml\n"
        "target_repo: sumipan/issuesmith\n"
        "base_branch: main\n"
        f"allow_paths:\n{paths_yaml}\n"
        "scope_gate:\n"
        "  enabled: false\n"
        "```\n\n"
        f"## Design\n\n## Changed Files\n{header}\n|---|---|---|---|\n{table}\n"
    )


def _ac_violation_body() -> str:
    body = _change_table_body(
        ["tests/only.py"],
        [
            ("pyproject.toml", lt.MODIFY),
            ("src/extra.py", lt.MODIFY),
        ],
    )
    return body + "\n## Dependencies\n\nsee #999 in prose\n"


def _run_body_verify(step: str, argv: list[str]) -> tuple[int, str, str]:
    out_buf = StringIO()
    err_buf = StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out_buf, err_buf
    try:
        rc = main(step, argv)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    return rc, out_buf.getvalue(), err_buf.getvalue()


def test_body_file_json_matches_collect_violations(tmp_path, monkeypatch):
    """Refs #10375 AC1."""
    _write_config(tmp_path, monkeypatch, _base_config())
    body = _ac_violation_body()
    body_path = tmp_path / "body.md"
    body_path.write_text(body, encoding="utf-8")
    labels_path = tmp_path / "labels.txt"
    labels_path.write_text("area:core\n", encoding="utf-8")

    expected_ids = [v.rule_id for v in collect_violations(body, ["area:core"])]
    assert expected_ids

    rc, out, _ = _run_body_verify(
        "b1",
        ["--body-file", str(body_path), "--labels-file", str(labels_path), "--json"],
    )
    payload = json.loads(out)
    assert [v["rule_id"] for v in payload["violations"]] == expected_ids
    assert rc == 1


def test_body_file_reports_scope_size_limit_from_config(tmp_path, monkeypatch):
    """Refs #10375 AC2."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_config(scope_size={"max_files": 2, "max_concerns": 4}),
    )
    body = _change_table_body(
        ["src/**"],
        [
            ("src/a.py", "Modify"),
            ("src/b.py", "Modify"),
            ("src/c.py", "Modify"),
        ],
    )
    body_path = tmp_path / "body.md"
    body_path.write_text(body, encoding="utf-8")

    rc, out, _ = _run_body_verify("b1", ["--body-file", str(body_path), "--json"])
    payload = json.loads(out)
    assert rc == 1
    assert any(v["rule_id"] == "scope_size.too_many_files" for v in payload["violations"])
    assert payload["limits"]["scope_size"]["max_files"] == 2


def test_body_file_limits_apply_scope_gate_override(tmp_path, monkeypatch):
    """Refs #10375 AC3."""
    _write_config(
        tmp_path,
        monkeypatch,
        _base_config(scope_gate={"max_files": 50, "max_lines": 9000, "enabled": True}),
    )
    body = (
        "```yaml\n"
        "target_repo: sumipan/issuesmith\n"
        "base_branch: main\n"
        "allow_paths:\n"
        '  - "**"\n'
        "scope_gate:\n"
        "  max_lines: 123\n"
        "```\n\n"
        "## Design\n"
    )
    body_path = tmp_path / "body.md"
    body_path.write_text(body, encoding="utf-8")

    _, out, _ = _run_body_verify("b1", ["--body-file", str(body_path), "--json"])
    limits = json.loads(out)["limits"]["scope_gate"]
    assert limits["max_lines"] == 123
    assert limits["max_files"] == 50


def test_body_file_issue_number_suppresses_self_reference(tmp_path, monkeypatch):
    """Refs #10375 AC4."""
    _write_config(tmp_path, monkeypatch, _base_config())
    body = _VALID_BODY + "\n## Dependencies\n\ncontext #42 only\n"
    body_path = tmp_path / "body.md"
    body_path.write_text(body, encoding="utf-8")

    _, out_no_issue, _ = _run_body_verify("b1", ["--body-file", str(body_path), "--json"])
    ids_no_issue = {v["rule_id"] for v in json.loads(out_no_issue)["violations"]}
    assert "deps.unparsed_dependency_section" in ids_no_issue

    _, out_with_issue, _ = _run_body_verify(
        "b1", ["42", "--body-file", str(body_path), "--json"]
    )
    ids_with_issue = {v["rule_id"] for v in json.loads(out_with_issue)["violations"]}
    assert "deps.unparsed_dependency_section" not in ids_with_issue


def test_body_file_does_not_call_forge_or_write_metrics(tmp_path, monkeypatch):
    """Refs #10375 AC5."""
    metrics_path = tmp_path / "metrics.jsonl"
    _write_config(
        tmp_path,
        monkeypatch,
        _base_config(paths={"metrics": str(metrics_path)}),
    )
    body_path = tmp_path / "body.md"
    body_path.write_text(_VALID_BODY, encoding="utf-8")

    forge_called: list[str] = []

    def _boom():
        forge_called.append("yes")
        raise AssertionError("forge must not be used")

    monkeypatch.setattr("ghdag.forge.get_forge", _boom)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    rc, _, _ = _run_body_verify("b1", ["--body-file", str(body_path)])
    assert rc in (0, 1)
    assert not forge_called
    assert not metrics_path.exists()


def test_body_file_read_only_allowed(tmp_path, monkeypatch, capsys):
    """Refs #10375 AC6."""
    _write_config(tmp_path, monkeypatch, _base_config())
    body_path = tmp_path / "body.md"
    body_path.write_text(_VALID_BODY, encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["verify", "b1", "--body-file", str(body_path)])
    assert exc_info.value.code == 0

    with pytest.raises(SystemExit) as exc_info_issue:
        cli.main(["verify", "b1", "1"])
    assert exc_info_issue.value.code != 0
    assert "error[READ_ONLY]:" in capsys.readouterr().err


def test_body_file_clean_body_reports_none(tmp_path, monkeypatch):
    """Refs #10375 AC7."""
    _write_config(tmp_path, monkeypatch, _base_config())
    body_path = tmp_path / "body.md"
    body_path.write_text(_VALID_BODY, encoding="utf-8")

    rc, out, _ = _run_body_verify("b1", ["--body-file", str(body_path)])
    assert rc == 0
    assert out == "VERIFY_FAILED_CHECKS: (none)\n"


def test_body_file_missing_file_is_not_found(tmp_path, monkeypatch):
    """Refs #10375 AC8."""
    _write_config(tmp_path, monkeypatch, _base_config())
    missing = tmp_path / "missing.md"
    rc, out, err = _run_body_verify("b1", ["--body-file", str(missing)])
    assert rc == 1
    assert out == ""
    assert err.splitlines()[0].startswith("error[NOT_FOUND]:")


def test_body_file_rejects_meaningless_flags(tmp_path, monkeypatch):
    """Refs #10375 AC9."""
    _write_config(tmp_path, monkeypatch, _base_config())
    body_path = tmp_path / "body.md"
    body_path.write_text(_VALID_BODY, encoding="utf-8")
    labels_path = tmp_path / "labels.txt"
    labels_path.write_text("x\n", encoding="utf-8")

    cases = [
        ["1", "--json"],
        ["--labels-file", str(labels_path)],
        ["--body-file", str(body_path), "--dry-run"],
        ["--body-file", str(body_path), "--no-apply-deterministic"],
    ]
    for argv in cases:
        err_buf = StringIO()
        old_err = sys.stderr
        sys.stderr = err_buf
        try:
            with pytest.raises(SystemExit) as exc_info:
                main("b1", argv)
            assert exc_info.value.code == 2
        finally:
            sys.stderr = old_err
        assert err_buf.getvalue().splitlines()[0].startswith("error[INVALID_VALUE]:")
