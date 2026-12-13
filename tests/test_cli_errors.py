"""CLI surfaces code + hint for user-facing failures. refs #9168."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import tests.conftest as conftest_mod
from issuesmith.config import reset_config_cache


def _patch_engine_paths(
    monkeypatch,
    tmp_path: Path,
    *,
    state_file: Path | None = None,
    workflow_file: Path | None = None,
) -> None:
    import issuesmith.engine as engine_mod

    monkeypatch.setattr(engine_mod, "REPO_ROOT", tmp_path)
    if state_file is not None:
        monkeypatch.setattr(engine_mod, "STATE_FILE", state_file)
        monkeypatch.setattr(engine_mod, "_engine_state_path_explicit", lambda: True)
    if workflow_file is not None:
        monkeypatch.setattr(engine_mod, "WORKFLOW_FILE", workflow_file)


def _patch_queue_paths(
    monkeypatch,
    *,
    quota_path: Path,
    engine_state_path: Path,
) -> None:
    import issuesmith.queue as queue_mod

    monkeypatch.setattr(queue_mod, "QUOTA_STATE_PATH", quota_path)
    monkeypatch.setattr(queue_mod, "ENGINE_STATE_PATH", engine_state_path)


def _write_config(tmp_path: Path, monkeypatch, extra: dict | None = None) -> Path:
    cfg_path = tmp_path / "issuesmith.yaml"
    payload: dict = {"repo": "org/repo"}
    for key, value in conftest_mod._TEST_DECLARATION.items():
        payload.setdefault(key, value)
    if extra:
        extra_paths = extra.pop("paths", None)
        payload.update(extra)
        if extra_paths:
            paths = dict(payload.get("paths") or {})
            paths.update(extra_paths)
            payload["paths"] = paths
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return cfg_path


def _assert_stderr_contract(
    capsys,
    *,
    code: str,
    exit_code: int,
    exc_info: pytest.ExceptionInfo,
) -> None:
    assert exc_info.value.code == exit_code
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0].startswith(f"error[{code}]:")
    assert any(line.startswith("hint:") for line in lines)
    assert "Traceback" not in err


def _write_quota(path: Path, engines: dict[str, str]) -> None:
    observed_at = "2026-09-10T09:19:19.749925+00:00"
    engine_payloads: dict[str, dict] = {}
    for name, status in engines.items():
        payload: dict = {
            "status": status,
            "observed_at": observed_at,
            "reason": "t",
            "resume_at": None,
        }
        if status == "paused":
            payload["sources"] = [
                {
                    "kind": "budget",
                    "reason": "t",
                    "until": None,
                    "set_by": "t",
                    "observed_at": observed_at,
                    "available": False,
                }
            ]
        engine_payloads[name] = payload
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "deferred_tasks": {},
                "draining_engines": {},
                "running_tasks": {},
                "engines": engine_payloads,
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "mode_args",
    [
        ["--gate", "deps_format"],
        ["--step", "p1"],
    ],
)
def test_gate_preflight_missing_labels_file_reports_not_found(
    tmp_path: Path, monkeypatch, capsys, mode_args: list[str]
) -> None:
    """refs #9804 AC3."""
    from issuesmith import cli

    _write_config(
        tmp_path,
        monkeypatch,
        {"steps": {"p1": {"requires": []}}},
    )
    body_path = tmp_path / "body.md"
    body_path.write_text("## Overview\n", encoding="utf-8")
    missing_labels = tmp_path / "no-such-labels.txt"
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "gate-preflight",
                *mode_args,
                "--body-file",
                str(body_path),
                "--labels-file",
                str(missing_labels),
            ]
        )
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0].startswith("error[NOT_FOUND]:")
    assert str(missing_labels) in captured.err


def test_gate_preflight_duplicate_heading_reports_invalid_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-1."""
    from issuesmith import cli

    _write_config(tmp_path, monkeypatch)
    body_path = tmp_path / "body.md"
    body_path.write_text(
        "## Dependencies\na\n\n## Dependencies\nb\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "gate-preflight",
                "--gate",
                "deps_format",
                "--body-file",
                str(body_path),
            ]
        )
    _assert_stderr_contract(capsys, code="INVALID_VALUE", exit_code=2, exc_info=exc_info)


def test_gate_preflight_ac_format_non_yaml_leading_block_has_no_traceback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-2."""
    from issuesmith import cli

    _write_config(tmp_path, monkeypatch)
    body_path = tmp_path / "body.md"
    body_path.write_text(
        "```bash\n#!/bin/sh\n```\n\n"
        "## Acceptance Criteria\n\n"
        "```yaml\ngreps_must_be_empty:\n"
        "  - pattern: foo\n    paths:\n      - src\n"
        "paths_must_exist: []\n```\n\n- [ ] ac\n",
        encoding="utf-8",
    )
    labels_path = tmp_path / "labels.txt"
    labels_path.write_text("scope:milestone\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(
            [
                "gate-preflight",
                "--gate",
                "ac_format",
                "--body-file",
                str(body_path),
                "--labels-file",
                str(labels_path),
            ]
        )
    captured = capsys.readouterr()
    json.loads(captured.out)
    assert "Traceback" not in captured.err


def test_engine_switch_unknown_engine_reports_invalid_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-3."""
    from issuesmith import cli
    from issuesmith.config import get_config

    engine_state = tmp_path / "engine.yml"
    _write_config(
        tmp_path,
        monkeypatch,
        {"paths": {"engine_state": str(engine_state)}},
    )
    _patch_engine_paths(monkeypatch, tmp_path, state_file=engine_state)
    assert not engine_state.exists()
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["engine", "switch", "design", "nosuch"])
    _assert_stderr_contract(capsys, code="INVALID_VALUE", exit_code=2, exc_info=exc_info)
    assert not get_config().paths.engine_state.exists()


def test_engine_exec_unknown_engine_reports_invalid_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-4."""
    from issuesmith import cli

    _write_config(tmp_path, monkeypatch)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "engine",
                "exec",
                "design",
                str(prompt),
                "--engine",
                "nosuch",
            ]
        )
    _assert_stderr_contract(capsys, code="INVALID_VALUE", exit_code=2, exc_info=exc_info)


def test_engine_exec_missing_cwd_reports_invalid_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-5."""
    from issuesmith import cli

    _write_config(tmp_path, monkeypatch)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("x", encoding="utf-8")
    missing = tmp_path / "missing-dir"
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "engine",
                "exec",
                "design",
                str(prompt),
                "--cwd",
                str(missing),
            ]
        )
    _assert_stderr_contract(capsys, code="INVALID_VALUE", exit_code=2, exc_info=exc_info)


def test_engine_run_guarded_skipped_success_reports_invalid_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-6."""
    from issuesmith import cli

    _write_config(tmp_path, monkeypatch)
    template = tmp_path / "order.md"
    template.write_text("static", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "engine",
                "run-guarded",
                "design",
                str(template),
                "--success",
                "FOO_SKIPPED",
                "--failure-status",
                "FOO_FAILED",
            ]
        )
    _assert_stderr_contract(capsys, code="INVALID_VALUE", exit_code=2, exc_info=exc_info)


@pytest.mark.parametrize(
    ("state_yaml",),
    [
        ("- not-a-mapping\n",),
        ("design: claude\n",),
        (
            "design:\n  engine: nosuch\n  model: m\n"
            "implementation:\n  engine: cursor\n  model: m\n",
        ),
        (
            "design:\n  engine: claude\n  model: '  '\n"
            "implementation:\n  engine: cursor\n  model: m\n",
        ),
        (
            "design:\n  engine: claude\n  model: m\n  timeout_sec: 0\n"
            "implementation:\n  engine: cursor\n  model: m\n",
        ),
        (
            "design:\n  engine: claude\n  model: m\n  light_model: '  '\n"
            "implementation:\n  engine: cursor\n  model: m\n",
        ),
    ],
    ids=[
        "not_mapping",
        "role_not_mapping",
        "bad_engine",
        "empty_model",
        "bad_timeout",
        "empty_light_model",
    ],
)
def test_engine_show_malformed_state_reports_config_error(
    tmp_path: Path,
    monkeypatch,
    capsys,
    state_yaml: str,
) -> None:
    """refs #9168 AC-7."""
    from issuesmith import cli

    engine_state = tmp_path / "engine.yml"
    engine_state.write_text(state_yaml, encoding="utf-8")
    _write_config(
        tmp_path,
        monkeypatch,
        {"paths": {"engine_state": str(engine_state)}},
    )
    _patch_engine_paths(monkeypatch, tmp_path, state_file=engine_state)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["engine", "show"])
    _assert_stderr_contract(capsys, code="CONFIG_ERROR", exit_code=1, exc_info=exc_info)


def test_engine_check_non_mapping_workflow_reports_config_error(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-8."""
    from issuesmith import cli

    workflow = tmp_path / "workflow.yml"
    workflow.write_text("- list\n", encoding="utf-8")
    _write_config(
        tmp_path,
        monkeypatch,
        {"paths": {"workflow": str(workflow)}},
    )
    _patch_engine_paths(monkeypatch, tmp_path, workflow_file=workflow)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["engine", "check"])
    _assert_stderr_contract(capsys, code="CONFIG_ERROR", exit_code=1, exc_info=exc_info)


def test_lanes_check_all_engines_paused_reports_failed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """refs #9168 AC-9."""
    from issuesmith import cli

    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    lanes_path = tmp_path / "lanes.yaml"
    lanes_path.write_text("lanes:\n  a: [1]\n", encoding="utf-8")
    quota_path = tmp_path / "quota.json"
    engine_path = tmp_path / "engine.yml"
    _write_quota(quota_path, {"claude": "paused", "codex": "paused", "cursor": "paused"})
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "paths": {
                "lanes": str(lanes_path),
                "queue_state": str(queue_dir / "state.json"),
                "queue_lock": str(queue_dir / "lock"),
                "exec_jsonl": str(tmp_path / "jobs" / "exec.jsonl"),
                "done_dir": str(tmp_path / "jobs" / "done"),
                "quota_state": str(quota_path),
                "engine_state": str(engine_path),
            },
        },
    )
    (tmp_path / "jobs").mkdir()
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(queue_dir))
    _patch_queue_paths(
        monkeypatch,
        quota_path=quota_path,
        engine_state_path=engine_path,
    )
    from ghdag.forge import get_forge

    get_forge().issue_create("candidate", "body")
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["lanes", "check", "--json"])
    _assert_stderr_contract(capsys, code="FAILED", exit_code=1, exc_info=exc_info)
