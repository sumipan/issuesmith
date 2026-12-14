"""Develop line hooks tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.io import done as ghdag_done
from ghdag.metrics import FailureClass

from issuesmith.config import reset_config_cache
from issuesmith.lines.develop.hooks import (
    COMMENT_MARKER,
    DevelopLineHooks,
    _stderr_tail,
    format_failure_comment,
    parse_line_key,
)
from issuesmith.task_failure import parse_records
from tests.workflows._develop_host import (
    _PACKAGE_FILES,
    _REPO_ROOT,
    _run_dag_once,
)


@pytest.fixture
def develop_hooks_forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Local forge + reference develop config for develop_hooks tests (nexus#7150)."""
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_PACKAGE_FILES / "issuesmith.yaml"))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    yield client
    reset_config_cache()

def _ensure_issue_number(client, number: int) -> None:
    while True:
        n = client.issue_create("padding", "")
        if n >= number:
            return

def _comment_count(client, number: int) -> int:
    return len(client.get_issue_comments(number))

def test_develop_hooks_machine_readable_record_matches_human_body(develop_hooks_forge) -> None:
    """Refs #8076 AC4."""
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    lines = ["line-%d" % i for i in range(31)]
    long_stderr = "\n".join(lines + ["x" * 1600])
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(
        failure_class=FailureClass.TIMEOUT,
        engine=None,
        stderr_path=None,
    )
    before = _comment_count(client, 42)
    DevelopLineHooks().on_task_failure("u-hook", task, 1, long_stderr, metrics)
    assert _comment_count(client, 42) == before + 1
    body = client.get_issue_comments(42)[-1]["body"]
    assert COMMENT_MARKER in body
    assert "python3 -m issuesmith resume 42 --from verify --handler develop" in body
    assert "RECOVERY:" in body
    records = parse_records(body)
    assert len(records) == 1
    record = records[0]
    assert record["task"] == "u-hook"
    assert record["step"] == "verify"
    assert record["returncode"] == 1
    assert record["failure_class"] == FailureClass.TIMEOUT.value
    expected_tail = _stderr_tail(long_stderr)
    assert record["stderr_tail"] == expected_tail

def test_develop_hooks_comments_once_on_line_task_failure(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    assert client.issue_get(42, fields=["number"])["number"] == 42
    before = _comment_count(client, 42)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("task-uuid-1", task, 1, "boom", metrics)
    assert _comment_count(client, 42) == before + 1
    body = client.get_issue_comments(42)[-1]["body"]
    assert "<!-- issuesmith-task-failure -->" in body
    assert "verify" in body
    assert "boom" in body
    assert "python3 -m issuesmith resume 42 --from verify --handler develop" in body

def test_develop_hooks_parses_generation_key(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42:3",
        annotations={"step_name": "implement"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("uuid-g", task, 2, "err", metrics)
    assert _comment_count(client, 42) == before + 1

def test_develop_hooks_ignores_non_line_task(develop_hooks_forge) -> None:
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    hooks = DevelopLineHooks()
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    for key in (None, "other:develop:42", "issuesmith:develop:abc"):
        task = SimpleNamespace(idempotency_key=key, annotations={})
        hooks.on_task_failure("u", task, 1, "x", metrics)
    assert _comment_count(client, 42) == before

_DAG_HOOK_METHODS = (
    "on_task_start",
    "on_task_success",
    "on_task_failure",
    "on_task_rejected",
    "on_task_dep_failed",
    "on_task_empty_result",
    "on_task_cancelled",
    "on_task_progress",
    "on_shutdown",
    "check_promote_target",
)

def test_develop_hooks_module_loads_declared_hooks_class() -> None:
    """Refs sumipan/issuesmith#8061 AC1."""
    import issuesmith.lines.develop.hooks as hook_mod

    assert hook_mod.HOOKS_CLASS is DevelopLineHooks
    hooks = hook_mod.HOOKS_CLASS()
    assert type(hooks).__name__ == "DevelopLineHooks"
    for name in _DAG_HOOK_METHODS:
        assert callable(getattr(hooks, name)), name

def test_develop_hooks_parse_line_key_accepts_configured_workflows() -> None:
    """Refs sumipan/issuesmith#8061 AC2."""
    namespaces = {"issuesmith", "bump"}
    assert parse_line_key("issuesmith:develop:42", namespaces) == ("develop", 42)
    assert parse_line_key("bump:bump:43:2", namespaces) == ("bump", 43)
    assert parse_line_key("factory:develop:42", namespaces) is None
    assert parse_line_key("issuesmith:develop:ff", namespaces) is None
    assert parse_line_key("issuesmith:develop", namespaces) is None
    assert parse_line_key(42, namespaces) is None

def test_develop_hooks_comment_includes_engine_and_optional_stderr_path() -> None:
    """Refs sumipan/issuesmith#8061 AC4."""
    minimal = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=None,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert "- engine: `-`" in minimal
    assert "stderr path" not in minimal
    full = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=None,
        stderr_text="",
        engine="codex",
        stderr_path="stderr/u/run-r0.log",
    )
    assert "- engine: `codex`" in full
    assert "- stderr path: `stderr/u/run-r0.log`" in full

def test_develop_hooks_timeout_comment_adds_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC5."""
    body = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=124,
        failure_class=FailureClass.TIMEOUT.value,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert body.count("RECOVERY:") == 1
    assert "task time limit" in body
    assert "worktree branch" in body

def test_develop_hooks_interactive_prompt_comment_adds_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC6."""
    body = format_failure_comment(
        issue=1,
        handler="develop",
        step="verify",
        task_uuid="u1",
        returncode=1,
        failure_class=FailureClass.INTERACTIVE_PROMPT.value,
        stderr_text="",
        engine=None,
        stderr_path=None,
    )
    assert body.count("RECOVERY:") == 1
    assert "non-interactive" in body
    assert "do not switch engines" in body

def test_develop_hooks_other_failure_omits_recovery() -> None:
    """Refs sumipan/issuesmith#8061 AC7."""
    for failure_class in (None, FailureClass.ENGINE_ERROR.value):
        body = format_failure_comment(
            issue=1,
            handler="develop",
            step="verify",
            task_uuid="u1",
            returncode=1,
            failure_class=failure_class,
            stderr_text="",
            engine=None,
            stderr_path=None,
        )
        assert "RECOVERY:" not in body

def test_develop_hooks_swallows_forge_error(develop_hooks_forge, monkeypatch, capsys) -> None:
    """Refs sumipan/issuesmith#8061 AC8."""
    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    client.issue_comment = MagicMock(side_effect=RuntimeError("forge-down"))
    monkeypatch.setattr("issuesmith.lines.develop.hooks.get_forge", lambda: client)
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("u", task, 1, "stderr", metrics)
    assert _comment_count(client, 42) == before
    err = capsys.readouterr().err
    assert "failure comment failed" in err

@pytest.fixture
def develop_hooks_minimal_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """issuesmith.yaml with label_namespace only (no observe.workflows). Refs #8061 AC9."""
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    config_path = tmp_path / "issuesmith.yaml"
    config_path.write_text(
        yaml.safe_dump({"repo": "example/reference-host", "label_namespace": "issuesmith"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(config_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    yield client
    reset_config_cache()

def test_develop_hooks_without_observe_workflows_uses_label_namespace(
    develop_hooks_minimal_config,
) -> None:
    """Refs sumipan/issuesmith#8061 AC9."""
    client = develop_hooks_minimal_config
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    metrics = SimpleNamespace(failure_class=None, engine="shell", stderr_path=None)
    DevelopLineHooks().on_task_failure(
        "u-line",
        SimpleNamespace(
            idempotency_key="issuesmith:develop:42",
            annotations={"step_name": "implement"},
        ),
        1,
        "impl failed",
        metrics,
    )
    DevelopLineHooks().on_task_failure(
        "u-gen",
        SimpleNamespace(
            idempotency_key="issuesmith:develop:42:2",
            annotations={"step_name": "verify"},
        ),
        2,
        "verify failed",
        metrics,
    )
    hooks = DevelopLineHooks()
    bad_metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    for key in ("factory:develop:42", "issuesmith:develop:xy"):
        hooks.on_task_failure(
            "u-bad",
            SimpleNamespace(idempotency_key=key, annotations={}),
            1,
            "x",
            bad_metrics,
        )
    assert _comment_count(client, 42) == before + 2

def _shell_task(
    host: Path,
    *,
    uuid: str,
    exit_code: int,
    idempotency_key: str,
    step_name: str | None = None,
    result_name: str | None = None,
) -> dict:
    jobs = host / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    order = jobs / f"order-{uuid}.md"
    if exit_code == 0:
        order.write_text(f"exec /bin/sh -c 'exit {exit_code}'\n", encoding="utf-8")
    else:
        order.write_text(
            f"exec /bin/sh -c 'echo {uuid} failed >&2; exit {exit_code}'\n",
            encoding="utf-8",
        )
    record: dict = {
        "uuid": uuid,
        "command": f"bash -o pipefail {order}",
        "idempotency_key": idempotency_key,
    }
    if result_name is not None:
        record["result_path"] = f"jobs/{result_name}"
    annotations: dict[str, str] = {}
    if step_name is not None:
        annotations["step_name"] = step_name
    if annotations:
        record["annotations"] = annotations
    return record

def test_develop_hooks_cli_routes_failures_to_matching_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#8061 AC3."""
    issue_n = 120
    issue_m = 121
    issue_k = 122
    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    host = tmp_path / "host"
    (host / "jobs" / "done").mkdir(parents=True)
    config_src = yaml.safe_load((_PACKAGE_FILES / "issuesmith.yaml").read_text(encoding="utf-8"))
    config_src["observe"] = {"workflows": [{"name": "bump", "label_namespace": "bump"}]}
    config_path = tmp_path / "issuesmith.yaml"
    config_path.write_text(yaml.safe_dump(config_src), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "GHDAG_FORGE": "local",
        "GHDAG_FORGE_ROOT": str(forge_root),
        "ISSUESMITH_CONFIG": str(config_path),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("GITHUB_TOKEN", None)
    env.pop("GH_TOKEN", None)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(config_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    for number in (issue_n, issue_m, issue_k):
        _ensure_issue_number(client, number)
    for number in (issue_n, issue_m, issue_k):
        assert client.issue_get(number, fields=["number"])["number"] == number
    before_n = _comment_count(client, issue_n)
    before_m = _comment_count(client, issue_m)
    before_k = _comment_count(client, issue_k)
    records = [
        _shell_task(
            host,
            uuid="ac3-ok",
            exit_code=0,
            idempotency_key=f"issuesmith:develop:{issue_n}",
        ),
        _shell_task(
            host,
            uuid="ac3-n-fail",
            exit_code=1,
            idempotency_key=f"issuesmith:develop:{issue_n}:2",
            step_name="verify",
        ),
        _shell_task(
            host,
            uuid="ac3-m-fail",
            exit_code=1,
            idempotency_key=f"bump:bump:{issue_m}",
            step_name="prepare",
        ),
        _shell_task(
            host,
            uuid="ac3-k-skip",
            exit_code=1,
            idempotency_key=f"other:develop:{issue_k}",
        ),
    ]
    exec_path = host / "jobs" / "exec.jsonl"
    exec_path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    _run_dag_once(
        env,
        host,
        hook_modules=[
            "issuesmith.lines.develop.hooks",
            "develop_line_stop_hooks",
        ],
    )
    done_dir = host / "jobs" / "done"
    assert ghdag_done.interpret_done(ghdag_done.read_done_content(done_dir, "ac3-ok")) == "success"
    for failed in ("ac3-n-fail", "ac3-m-fail", "ac3-k-skip"):
        assert ghdag_done.interpret_done(ghdag_done.read_done_content(done_dir, failed)) != "success"
    assert _comment_count(client, issue_n) == before_n + 1
    assert _comment_count(client, issue_m) == before_m + 1
    assert _comment_count(client, issue_k) == before_k
    body_n = client.get_issue_comments(issue_n)[-1]["body"]
    body_m = client.get_issue_comments(issue_m)[-1]["body"]
    assert COMMENT_MARKER in body_n
    assert "stderr/" in body_n
    assert f"resume {issue_n} --from verify --handler develop" in body_n
    assert f"resume {issue_m} --from prepare --handler bump" in body_m
    reset_config_cache()


@pytest.fixture
def develop_hooks_queue(tmp_path: Path, develop_hooks_forge, monkeypatch: pytest.MonkeyPatch):
    """Queue dir + phase record store for develop hook projection tests (#9890)."""
    qdir = tmp_path / "queue"
    qdir.mkdir()
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(qdir))
    from issuesmith.config import get_config
    from issuesmith.queue_store import QueueStore

    return develop_hooks_forge, QueueStore(), get_config().label_namespace


def test_hooks_start_marks_develop_running_and_clears_attention(develop_hooks_queue) -> None:
    """Refs #9890 AC1."""
    client, store, ns = develop_hooks_queue
    issue = 50
    _ensure_issue_number(client, issue)
    store.set_issue_phases(issue, {"design": "done"})
    client.issue_update(
        issue,
        labels_add=[f"{ns}:design-done", f"{ns}:andon-decision", f"{ns}:waiting"],
    )
    task = SimpleNamespace(
        idempotency_key=f"{ns}:develop:{issue}",
        annotations={"step_name": "prepare"},
    )
    DevelopLineHooks().on_task_start("u-start", task)
    assert store.issue_phases(issue) == {"design": "done", "develop": "running"}
    labels = {lb["name"] for lb in client.issue_get(issue, fields=["labels"])["labels"]}
    assert f"{ns}:develop-running" in labels
    assert not any(lb.endswith(":andon-decision") for lb in labels)
    assert f"{ns}:waiting" not in labels


def test_hooks_success_only_final_develop_step_marks_done(develop_hooks_queue) -> None:
    """Refs #9890 AC2."""
    client, store, ns = develop_hooks_queue
    issue = 51
    _ensure_issue_number(client, issue)
    store.set_issue_phases(issue, {"develop": "running"})
    client.issue_update(issue, labels_add=[f"{ns}:develop-running"])
    hooks = DevelopLineHooks()
    mid = SimpleNamespace(
        idempotency_key=f"{ns}:develop:{issue}",
        annotations={"step_name": "verify"},
    )
    hooks.on_task_success("u-mid", mid, SimpleNamespace())
    assert store.issue_phases(issue) == {"develop": "running"}
    final = SimpleNamespace(
        idempotency_key=f"{ns}:develop:{issue}",
        annotations={"step_name": "merge"},
    )
    hooks.on_task_success("u-final", final, SimpleNamespace())
    assert store.issue_phases(issue) == {"develop": "done"}
    labels = {lb["name"] for lb in client.issue_get(issue, fields=["labels"])["labels"]}
    assert f"{ns}:develop-done" in labels


def test_hooks_failure_with_andon_drops_running_phase(develop_hooks_queue) -> None:
    """Refs #9890 AC3."""
    from ghdag.metrics import FailureClass

    client, store, ns = develop_hooks_queue
    issue = 52
    _ensure_issue_number(client, issue)
    store.set_issue_phases(issue, {"develop": "running"})
    client.issue_update(issue, labels_add=[f"{ns}:develop-running", f"{ns}:andon-blocked"])
    before = _comment_count(client, issue)
    task = SimpleNamespace(
        idempotency_key=f"{ns}:develop:{issue}",
        annotations={"step_name": "implement"},
    )
    metrics = SimpleNamespace(failure_class=FailureClass.ENGINE_ERROR, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("u-fail", task, 1, "boom", metrics)
    assert store.issue_phases(issue) == {}
    labels = {lb["name"] for lb in client.issue_get(issue, fields=["labels"])["labels"]}
    assert f"{ns}:andon-blocked" in labels
    assert f"{ns}:develop-running" not in labels
    assert _comment_count(client, issue) == before + 1


def test_hooks_failure_without_andon_keeps_running(develop_hooks_queue) -> None:
    """Refs #9890 AC4."""

    client, store, ns = develop_hooks_queue
    issue = 53
    _ensure_issue_number(client, issue)
    store.set_issue_phases(issue, {"develop": "running"})
    client.issue_update(issue, labels_add=[f"{ns}:develop-running"])
    task = SimpleNamespace(
        idempotency_key=f"{ns}:develop:{issue}",
        annotations={"step_name": "implement"},
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("u-fail", task, 1, "stderr", metrics)
    assert store.issue_phases(issue) == {"develop": "running"}
    labels = {lb["name"] for lb in client.issue_get(issue, fields=["labels"])["labels"]}
    assert f"{ns}:develop-running" in labels


def test_hooks_line_configs_write_separate_queue_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9890 AC5 — per-line queue_state via line_configs."""
    from issuesmith.config import get_config, reset_config_cache

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    lane_state = tmp_path / "lane-queue-state.json"
    lane_yaml = tmp_path / "lane.yaml"
    lane_yaml.write_text(
        yaml.safe_dump(
            {
                "repo": "example/lane",
                "label_namespace": "lane",
                "paths": {"queue_state": str(lane_state.name)},
                "phases": [
                    {
                        "name": "deploy",
                        "role": "implementation",
                        "entry_step": "deploy",
                        "handler": "deploy",
                        "steps": ["deploy"],
                    }
                ],
                "steps": {"deploy": {"module": "issuesmith.lines.develop.prepare"}},
            }
        ),
        encoding="utf-8",
    )
    runner_yaml = tmp_path / "issuesmith.yaml"
    runner_src = yaml.safe_load((_PACKAGE_FILES / "issuesmith.yaml").read_text(encoding="utf-8"))
    runner_src["line_configs"] = {"lane": str(lane_yaml.name)}
    runner_yaml.write_text(yaml.safe_dump(runner_src), encoding="utf-8")
    monkeypatch.delenv("ISSUESMITH_QUEUE_DIR", raising=False)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(runner_yaml))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    runner_cfg = get_config()
    runner_state_path = runner_cfg.paths.queue_state
    assert not runner_state_path.exists()
    client = get_forge()
    issue = 54
    _ensure_issue_number(client, issue)
    hooks = DevelopLineHooks()
    lane_task = SimpleNamespace(
        idempotency_key=f"lane:deploy:{issue}",
        annotations={"step_name": "deploy"},
    )
    hooks.on_task_start("u-lane", lane_task)
    assert lane_state.is_file()
    assert json.loads(lane_state.read_text(encoding="utf-8"))["issue_phases"].get(str(issue)) == {
        "deploy": "running"
    }
    assert not runner_state_path.exists()
    other_task = SimpleNamespace(
        idempotency_key=f"other:deploy:{issue}",
        annotations={"step_name": "deploy"},
    )
    before_lane = lane_state.read_text(encoding="utf-8")
    hooks.on_task_start("u-other", other_task)
    assert lane_state.read_text(encoding="utf-8") == before_lane
    reset_config_cache()


def _preexisting_result(
    *,
    target_repo: str,
    base_branch: str,
    cases: list[tuple[str, str]],
    command: tuple[str, ...],
    base_commit: str,
) -> str:
    from issuesmith.preexisting_failures import PreexistingFailure, PreexistingReport, format_block

    failures = tuple(
        PreexistingFailure(
            test_id=test_id,
            file=file_path,
            base_commit=base_commit,
            command=command,
        )
        for test_id, file_path in cases
    )
    return format_block(
        PreexistingReport(
            target_repo=target_repo,
            base_branch=base_branch,
            failures=failures,
        )
    )


def test_develop_hooks_appends_preexisting_on_non_final_success(
    develop_hooks_forge,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9981 AC-3."""
    from issuesmith.lines.develop.hooks import DevelopLineHooks
    from issuesmith.preexisting_failures import read_records

    commit = "d" * 40
    record_file = tmp_path / "issuesmith-preexisting-failures.jsonl"
    monkeypatch.setattr(
        "issuesmith.preexisting_failures.record_path",
        lambda _cfg: record_file,
    )
    result_path = tmp_path / "p1-result.md"
    result_path.write_text(
        _preexisting_result(
            target_repo="sumipan/issuesmith",
            base_branch="main",
            cases=[("S::one", "tests/one.py"), ("S::two", "tests/two.py")],
            command=("pytest", "tests"),
            base_commit=commit,
        ),
        encoding="utf-8",
    )
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
        result_path=str(result_path),
    )
    metrics = SimpleNamespace()
    DevelopLineHooks().on_task_success("u-pre", task, metrics)
    rows = read_records(record_file)
    assert len(rows) == 2
    for row in rows:
        assert row["target_repo"] == "sumipan/issuesmith"
        assert row["base_branch"] == "main"
        assert row["issue"] == 42
        assert row["step"] == "verify"
        assert row["base_commit"] == commit
        assert row["command"] == ["pytest", "tests"]
    test_ids = {row["test_id"] for row in rows}
    assert test_ids == {"S::one", "S::two"}


def test_develop_hooks_appends_preexisting_on_failure_and_still_comments(
    develop_hooks_forge,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9981 AC-4."""
    from issuesmith.lines.develop.hooks import DevelopLineHooks
    from issuesmith.preexisting_failures import read_records

    client = develop_hooks_forge
    _ensure_issue_number(client, 42)
    before = _comment_count(client, 42)
    commit = "e" * 40
    record_file = tmp_path / "issuesmith-preexisting-failures.jsonl"
    monkeypatch.setattr(
        "issuesmith.preexisting_failures.record_path",
        lambda _cfg: record_file,
    )
    result_path = tmp_path / "fail-result.md"
    result_path.write_text(
        _preexisting_result(
            target_repo="sumipan/issuesmith",
            base_branch="main",
            cases=[("S::only", "tests/only.py")],
            command=("pytest",),
            base_commit=commit,
        ),
        encoding="utf-8",
    )
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
        result_path=str(result_path),
    )
    metrics = SimpleNamespace(failure_class=None, engine=None, stderr_path=None)
    DevelopLineHooks().on_task_failure("u-fail", task, 1, "boom", metrics)
    assert _comment_count(client, 42) == before + 1
    rows = read_records(record_file)
    assert len(rows) == 1
    assert rows[0]["test_id"] == "S::only"
    assert rows[0]["issue"] == 42


def test_develop_hooks_skips_record_file_when_result_has_no_preexisting_block(
    develop_hooks_forge,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9981 AC-5."""
    from issuesmith.lines.develop.hooks import DevelopLineHooks

    record_file = tmp_path / "issuesmith-preexisting-failures.jsonl"
    monkeypatch.setattr(
        "issuesmith.preexisting_failures.record_path",
        lambda _cfg: record_file,
    )
    result_path = tmp_path / "plain-result.md"
    result_path.write_text("plain stdout\n", encoding="utf-8")
    task = SimpleNamespace(
        idempotency_key="issuesmith:develop:42",
        annotations={"step_name": "verify"},
        result_path=str(result_path),
    )
    metrics = SimpleNamespace()
    DevelopLineHooks().on_task_success("u-plain", task, metrics)
    assert not record_file.exists()
