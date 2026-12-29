"""``run_verified`` in ``issuesmith.engine``: verify, recover, re-verify, metrics.

Covered: a passing verification, one recovery followed by a pass, recovery
exhausted with the ``on_failure`` callback, and the metrics rows written for a
passing verification, a failing verification and a failed engine run.

Not covered: failures of the target setup step (``ensure_setup``) and telling
transient engine errors apart (rate limits, quota, ``ENGINE_ERROR`` retries).

Only process boundaries are faked: the forge is the local one under ``tmp_path``,
LLM replies come from ``scripted_replies``, the temporary directory is
``tempfile.tempdir`` under ``tmp_path``, and the engine CLI is an ``sh`` stub on
``PATH`` (failed engine run only).
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith.config import reset_config_cache

_PY = sys.executable
_FAILED = "STEP_FAILED"
_OK = "STEP_DONE"
_FIRST_OUTPUT = "verify-output-marker"
_COUNTER_SCRIPT = (
    "import pathlib, sys\n"
    "counter = pathlib.Path(sys.argv[1])\n"
    "n = int(counter.read_text()) if counter.exists() else 0\n"
    "counter.write_text(str(n + 1))\n"
    f"if n < int(sys.argv[2]):\n    print('{_FIRST_OUTPUT}'); sys.exit(1)\n"
)


def _block(status: str) -> str:
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch):
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue" / "q.jsonl"),
        "queue_state": str(tmp_path / "queue" / "s.json"),
        "queue_lock": str(tmp_path / "queue" / "q.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "quota_state": str(tmp_path / "quota.json"),
        "engine_state": str(tmp_path / "engine.yaml"),
        "worktrees_dir": str(tmp_path / "worktrees"),
    }
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in (
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_CALLER_STEP",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GHDAG_TASK_RECORDS",
    ):
        monkeypatch.delenv(name, raising=False)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))
    reset_config_cache()
    return tmp_path


class _Setup:
    def __init__(self, root: Path, *, failing_runs: int) -> None:
        self.main = root / "main.md"
        self.main.write_text("do the work\n")
        self.recover = root / "recover.md"
        self.recover.write_text("fix using $verify_report_filename\n")
        script = root / "verify.py"
        script.write_text(_COUNTER_SCRIPT)
        self.counter = root / "counter"
        self.verify_cmd = f'"{_PY}" "{script}" "{self.counter}" {failing_runs}'
        self.reports = Path(tempfile.tempdir)

    def replies(self, main: str | None = None) -> dict[str, str]:
        return {
            f"review:{self.main.name}": main if main is not None else _block(_OK),
            f"review:{self.recover.name}": "recovered\n",
        }

    def run(self, *, max_loops: int = 2, on_failure=None) -> int:
        with engine.scripted_replies(self.replies()):
            return engine.run_verified(
                "review",
                str(self.main),
                [],
                [_OK],
                _FAILED,
                self.verify_cmd,
                str(self.recover),
                max_loops=max_loops,
                on_failure=on_failure,
            )


def _rows(env: Path) -> list[dict]:
    path = env / "metrics.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_passing_verification_needs_no_recovery(env, capsys):
    setup = _Setup(env, failing_runs=0)

    assert setup.run() == 0

    out = capsys.readouterr().out
    assert "VERIFY: PASS (recovery_attempts=0)" in out
    assert not list(setup.reports.glob("issuesmith-verify-*.md"))


def test_failed_verification_runs_recovery_once_then_passes(env, capsys):
    setup = _Setup(env, failing_runs=1)

    assert setup.run() == 0

    captured = capsys.readouterr()
    assert "VERIFY: PASS (recovery_attempts=1)" in captured.out
    assert "recovered" in captured.err
    reports = list(setup.reports.glob("issuesmith-verify-*.md"))
    assert len(reports) == 1
    assert _FIRST_OUTPUT in reports[0].read_text()
    assert setup.counter.read_text() == "2"


def test_recovery_exhausted_fails_and_reports_verify_output(env, capsys):
    setup = _Setup(env, failing_runs=99)
    failures: list[engine.VerifiedFailure] = []

    assert setup.run(max_loops=2, on_failure=failures.append) == 1

    out = capsys.readouterr().out
    assert engine.extract_status_values(out) == [_FAILED]
    assert "REASON:" in out
    assert setup.counter.read_text() == "3"
    assert len(failures) == 1
    assert failures[0].kind == "verify_failed"
    assert _FIRST_OUTPUT in failures[0].detail


def test_main_order_rejection_skips_verification_and_notifies(env):
    setup = _Setup(env, failing_runs=0)
    failures: list[engine.VerifiedFailure] = []
    with engine.scripted_replies(setup.replies(main=_block("OTHER_DONE"))):
        rc = engine.run_verified(
            "review", str(setup.main), [], [_OK], _FAILED,
            setup.verify_cmd, str(setup.recover), on_failure=failures.append,
        )

    assert rc == 1
    assert not setup.counter.exists()
    assert [f.kind for f in failures] == ["declined"]


def test_main_order_unreadable_reply_block_is_reply_invalid(env):
    setup = _Setup(env, failing_runs=0)
    failures: list[engine.VerifiedFailure] = []
    reply = "done\n```ghdag\nstatus: success\n```\n"
    with engine.scripted_replies(setup.replies(main=reply)):
        rc = engine.run_verified(
            "review", str(setup.main), [], [_OK], _FAILED,
            setup.verify_cmd, str(setup.recover), on_failure=failures.append,
        )

    assert rc == 1
    assert not setup.counter.exists()
    assert [f.kind for f in failures] == ["reply_invalid"]
    assert failures[0].detail.startswith("REPLY_BLOCK_INVALID")


def _stub_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """Put an ``sh`` stub named after the role's engine CLI first on PATH."""
    cli = ENGINE_SPECS[engine.resolve(role).engine].cli
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / cli
    stub.write_text("#!/bin/sh\nexit 3\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def _row_with_status(env: Path, status: str) -> dict:
    rows = [r for r in _rows(env) if r.get("status") == status]
    assert len(rows) == 1
    return rows[0]


def test_metrics_row_for_passing_verification(env):
    _Setup(env, failing_runs=0).run()

    row = _row_with_status(env, "verify_pass")
    assert row["role"] == "review"
    assert row["engine"] == engine.resolve("review").engine


def test_metrics_row_for_failing_verification(env):
    _Setup(env, failing_runs=99).run(max_loops=0)

    row = _row_with_status(env, "verify_fail")
    assert row["role"] == "review"
    assert row["engine"] == engine.resolve("review").engine


def test_metrics_row_for_failed_engine_run(env, tmp_path, monkeypatch):
    setup = _Setup(env, failing_runs=0)
    _stub_engine(tmp_path, monkeypatch, "review")

    rc = engine.run_verified(
        "review", str(setup.main), [], [_OK], _FAILED,
        setup.verify_cmd, str(setup.recover),
    )

    assert rc == 1
    assert not setup.counter.exists()
    row = _row_with_status(env, "failed")
    assert row["role"] == "review"
    assert row["engine"] == engine.resolve("review").engine


def test_failed_reply_code_is_kept_on_the_declined_failure(env):
    setup = _Setup(env, failing_runs=0)
    failures: list[engine.VerifiedFailure] = []
    reply = (
        "```ghdag\nstatus: failed\ncode: DESIGN_NOT_NEEDED\n"
        "reason: no caller left\n```\n"
    )
    with engine.scripted_replies(setup.replies(main=reply)):
        rc = engine.run_verified(
            "review", str(setup.main), [], [_OK], _FAILED,
            setup.verify_cmd, str(setup.recover), on_failure=failures.append,
        )

    assert rc == 1
    assert [(f.kind, f.code, f.detail) for f in failures] == [
        ("declined", "DESIGN_NOT_NEEDED", "no caller left")
    ]
