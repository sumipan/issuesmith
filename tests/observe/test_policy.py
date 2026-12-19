"""tests/observe/test_policy.py -- policy evaluation and execution tests (AC-2, AC-5, AC-7)."""
from __future__ import annotations

from pathlib import Path

from ghdag.forge import get_forge

from issuesmith.andon import list_open
from issuesmith.config import ObserveConfig
from issuesmith.observe.events import (
    AllEnginesPausedEvent,
    DagTerminatedEvent,
    IssueStallEvent,
    LabelDriftEvent,
    OrphanExecEvent,
    SystemicStepFailureEvent,
)
from issuesmith.observe.policy import (
    AndonAction,
    HaltAction,
    RemoveRunningLabelAction,
    WaitAction,
    evaluate,
    execute,
)
from issuesmith.queue_store import QueueStore


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(queue_path=tmp_path / 'queue.jsonl', state_path=tmp_path / 'state.json', lock_path=tmp_path / 'lock')

class TestEvaluate:

    def test_systemic_failure_with_unknown_step_halts_all(self):
        cfg_obs = ObserveConfig()
        event = SystemicStepFailureEvent(step='unknown-step-xyz', failure_class='RuntimeError', issues=(200, 201))
        actions = evaluate([event], cfg_obs)
        halt_actions = [a for a in actions if isinstance(a, HaltAction)]
        assert halt_actions[0].scope == 'all'

    def test_issue_stall_returns_wait_only(self):
        """#6328: stall is observed via WaitAction, not an andon."""
        cfg_obs = ObserveConfig()
        event = IssueStallEvent(issue=300, phase='develop', minutes=150)
        actions = evaluate([event], cfg_obs)
        assert len(actions) == 1
        assert isinstance(actions[0], WaitAction)
        assert actions[0].reason
        assert not any((isinstance(a, AndonAction) for a in actions))

    def test_orphan_exec_returns_wait_only(self):
        """#6328: orphan exec is observed via WaitAction, not an andon."""
        cfg_obs = ObserveConfig()
        event = OrphanExecEvent(uuid='dead-beef', issue=301)
        actions = evaluate([event], cfg_obs)
        assert len(actions) == 1
        assert isinstance(actions[0], WaitAction)
        assert actions[0].reason
        assert not any((isinstance(a, AndonAction) for a in actions))

    def test_label_drift_produces_wait(self):
        cfg_obs = ObserveConfig()
        event = LabelDriftEvent(issue=400, add=('ns:queued',), remove=())
        actions = evaluate([event], cfg_obs)
        wait_actions = [a for a in actions if isinstance(a, WaitAction)]
        assert len(wait_actions) == 1

    def test_all_engines_paused_produces_wait(self):
        cfg_obs = ObserveConfig()
        event = AllEnginesPausedEvent(roles=('design', 'implementation'))
        actions = evaluate([event], cfg_obs)
        wait_actions = [a for a in actions if isinstance(a, WaitAction)]
        assert len(wait_actions) == 1

    def test_empty_events_produces_no_actions(self):
        cfg_obs = ObserveConfig()
        assert evaluate([], cfg_obs) == []

def test_remove_running_label_updates_phase_record(tmp_path, monkeypatch):
    """Refs #9445 — observe removes running from stored phase progress."""
    import yaml

    from issuesmith.config import reset_config_cache

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(tmp_path / "queue"))
    (tmp_path / "queue").mkdir()
    reset_config_cache()
    client = get_forge()
    issue = client.issue_create("running", "body")
    client.issue_update(
        issue,
        labels_add=["issuesmith:draft-done", "issuesmith:develop-running"],
    )
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    store = QueueStore()
    store.set_issue_phases(issue, {"draft": "done", "develop": "running"})
    execute(
        [RemoveRunningLabelAction(issue=issue, phase="develop")],
        store,
        sinks=[],
        client=client,
    )
    assert store.issue_phases(issue) == {"draft": "done"}
    reset_config_cache()


class TestExecute:

    def test_wait_action_does_nothing(self, tmp_path):
        store = _store(tmp_path)
        action = WaitAction(reason='just wait')
        execute([action], store, sinks=[])
        snap = store.snapshot()
        assert snap.halt is False

class TestObserveConfigOverrides:

    def test_stall_minutes_overrides_default(self):
        cfg = ObserveConfig(stall_minutes=30)
        assert cfg.stall_minutes == 30

    def test_systemic_min_issues_overrides_default(self):
        cfg = ObserveConfig(systemic_min_issues=3)
        assert cfg.systemic_min_issues == 3

    def test_systemic_window_minutes_overrides_default(self):
        cfg = ObserveConfig(systemic_window_minutes=120)
        assert cfg.systemic_window_minutes == 120

    def test_forge_max_consecutive_errors_overrides_default(self):
        cfg = ObserveConfig(forge_max_consecutive_errors=5)
        assert cfg.forge_max_consecutive_errors == 5

    def test_task_timeout_minutes_overrides_default(self):
        cfg = ObserveConfig(task_timeout_minutes=60)
        assert cfg.task_timeout_minutes == 60


def test_dag_terminated_andon_facts_include_failure_details():
    """Refs #8076 AC8."""
    event = DagTerminatedEvent(
        issue=12,
        key="issuesmith:impl:12",
        failed_step="p1",
        failed_uuid="u1",
        failure_class="TIMEOUT",
        stderr_tail="tail",
        namespace="issuesmith",
        result_path="/jobs/done/u1",
    )
    actions = evaluate([event], ObserveConfig())
    andon = next(a for a in actions if isinstance(a, AndonAction))
    assert andon.facts == {
        "failed_step": "p1",
        "trigger": "dag_terminated",
        "failure_class": "TIMEOUT",
        "stderr_tail": "tail",
    }
    assert andon.summary.startswith("DAG ")
    assert andon.evidence == "uuid=u1 result=/jobs/done/u1"


def test_dag_terminated_andon_omits_empty_failure_facts(tmp_path):
    """Refs #8076 AC8 empty failure_class and stderr_tail."""
    event = DagTerminatedEvent(
        issue=13,
        key="issuesmith:impl:13",
        failed_step="p1",
        failed_uuid="u1",
        namespace="issuesmith",
    )
    andon = next(a for a in evaluate([event], ObserveConfig()) if isinstance(a, AndonAction))
    assert andon.facts == {"failed_step": "p1", "trigger": "dag_terminated"}


def test_dag_terminated_execute_passes_facts_to_andon(tmp_path, monkeypatch):
    """Refs #8076 AC8 facts reach raised andon."""
    import yaml

    from issuesmith.config import reset_config_cache

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    store = _store(tmp_path)
    issue = client.issue_create("andon facts", "body")
    event = DagTerminatedEvent(
        issue=issue,
        key=f"issuesmith:impl:{issue}",
        failed_step="p1",
        failed_uuid="u1",
        failure_class="TIMEOUT",
        stderr_tail="tail",
        namespace="issuesmith",
        result_path="/jobs/done/u1",
    )
    execute(evaluate([event], ObserveConfig()), store, sinks=[], client=client)
    open_andons = list_open(client)
    assert len(open_andons) == 1
    assert open_andons[0].facts == {
        "failed_step": "p1",
        "trigger": "dag_terminated",
        "failure_class": "TIMEOUT",
        "stderr_tail": "tail",
    }
    reset_config_cache()


def test_dag_terminated_andon_carries_result_reason():
    """Refs #9129 AC7."""
    event = DagTerminatedEvent(
        issue=20,
        key="bump:bump:20",
        failed_step="pin",
        failed_uuid="u-pin",
        namespace="bump",
        result_code="PIN_FAILED",
        result_reason="REASON: no bump commit",
    )
    andon = next(a for a in evaluate([event], ObserveConfig()) if isinstance(a, AndonAction))
    assert andon.rule_id == "PIN_FAILED"
    assert andon.summary == (
        "DAG bump:bump:20 terminated at step pin\nREASON: no bump commit"
    )
    assert andon.facts["result_code"] == "PIN_FAILED"
    assert andon.facts["result_reason"] == "REASON: no bump commit"


def test_dag_terminated_andon_without_result_reason_keeps_summary():
    """Refs #9129 AC8."""
    event = DagTerminatedEvent(
        issue=21,
        key="bump:bump:21",
        failed_step="typecheck",
        failed_uuid="u-tc",
        namespace="bump",
    )
    andon = next(a for a in evaluate([event], ObserveConfig()) if isinstance(a, AndonAction))
    assert andon.summary == "DAG bump:bump:21 terminated at step typecheck"
    assert andon.rule_id == ""
    assert "result_code" not in andon.facts
    assert "result_reason" not in andon.facts


def test_dag_terminated_execute_passes_rule_id_to_andon(tmp_path, monkeypatch):
    """Refs #9129 AC9."""
    import yaml

    from issuesmith.config import reset_config_cache

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    client = get_forge()
    store = _store(tmp_path)
    issue = client.issue_create("rule id", "body")
    event = DagTerminatedEvent(
        issue=issue,
        key=f"issuesmith:impl:{issue}",
        failed_step="p1",
        failed_uuid="u9",
        namespace="issuesmith",
        result_code="PIN_FAILED",
        result_reason="REASON: no bump commit",
    )
    execute(evaluate([event], ObserveConfig()), store, sinks=[], client=client)
    open_andons = list_open(client)
    assert len(open_andons) == 1
    assert open_andons[0].rule_id == "PIN_FAILED"
    reset_config_cache()


def _policy_forge_env(tmp_path, monkeypatch):
    import yaml

    from issuesmith.config import get_config, reset_config_cache

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    reset_config_cache()
    return get_forge(), get_config(), _store(tmp_path)


def _closed_rows(metrics_path: Path) -> list[dict]:
    import json

    if not metrics_path.is_file():
        return []
    rows = []
    for line in metrics_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("event") == "andon_closed":
            rows.append(row)
    return rows


def test_execute_writes_andon_closed_for_closed_issue(tmp_path, monkeypatch):
    """Refs #10377 AC7."""
    from unittest.mock import patch

    from issuesmith.andon import Andon, answer, raise_andon

    client, cfg, store = _policy_forge_env(tmp_path, monkeypatch)
    metrics = cfg.paths.metrics
    issue_open = client.issue_create("left open", "body")
    raise_andon(
        client,
        Andon(
            id=f"wf:{issue_open}:p1:0",
            kind="blocked",
            issue=issue_open,
            step="p1",
            summary="unanswered",
        ),
        metrics_path=metrics,
    )
    issue_answered = client.issue_create("answered first", "body")
    answered = Andon(
        id=f"wf:{issue_answered}:p1:0",
        kind="blocked",
        issue=issue_answered,
        step="p1",
        summary="answered",
    )
    raise_andon(client, answered, metrics_path=metrics)
    with patch("issuesmith.andon._call_resume_hook"):
        answer(client, answered.id, "resume", metrics_path=metrics)
    client.issue_close(issue_answered, reason="not_planned")

    execute([], store, sinks=[], client=client)
    client.issue_close(issue_open, reason="not_planned")
    execute([], store, sinks=[], client=client)
    closed = _closed_rows(metrics)
    assert len(closed) == 1
    assert closed[0]["issue"] == issue_open
    assert closed[0]["reason"] == "issue_closed"
    assert closed[0]["state_reason"] == "not_planned"
    count = len(closed)
    execute([], store, sinks=[], client=client)
    assert len(_closed_rows(metrics)) == count


def test_execute_retries_andon_closed_after_write_failure(tmp_path, monkeypatch):
    """Refs #10377 — dropped issues stay tracked until write_closed_andons succeeds."""
    from unittest.mock import patch

    from issuesmith.andon import Andon, raise_andon

    client, cfg, store = _policy_forge_env(tmp_path, monkeypatch)
    metrics = cfg.paths.metrics
    issue = client.issue_create("write fails once", "body")
    raise_andon(
        client,
        Andon(
            id=f"wf:{issue}:p1:0",
            kind="blocked",
            issue=issue,
            step="p1",
            summary="needs close metric",
        ),
        metrics_path=metrics,
    )
    execute([], store, sinks=[], client=client)
    client.issue_close(issue, reason="not_planned")

    calls = {"n": 0}
    real_write = __import__("issuesmith.andon", fromlist=["write_closed_andons"]).write_closed_andons

    def flaky_write(client_arg, issue_num, *, after="", metrics_path=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("forge down")
        return real_write(client_arg, issue_num, after=after, metrics_path=metrics_path)

    with patch("issuesmith.andon.write_closed_andons", side_effect=flaky_write):
        execute([], store, sinks=[], client=client)
    assert _closed_rows(metrics) == []

    execute([], store, sinks=[], client=client)
    closed = _closed_rows(metrics)
    assert len(closed) == 1
    assert closed[0]["issue"] == issue
    assert closed[0]["reason"] == "issue_closed"


def test_execute_first_run_writes_no_andon_closed(tmp_path, monkeypatch):
    """Refs #10377 AC8."""
    from issuesmith.andon import Andon, to_comment
    from issuesmith.config import reset_config_cache

    client, cfg, store = _policy_forge_env(tmp_path, monkeypatch)
    metrics = cfg.paths.metrics
    issue = client.issue_create("already closed", "body")
    stale = Andon(
        id=f"wf:{issue}:p1:0",
        kind="blocked",
        issue=issue,
        step="p1",
        summary="stale",
    )
    client.issue_comment(issue, to_comment(stale))
    client.issue_close(issue, reason="not_planned")
    execute([], store, sinks=[], client=client)
    assert _closed_rows(metrics) == []
    reset_config_cache()


def test_execute_label_removed_not_repeated(tmp_path, monkeypatch):
    """Refs #10377 AC9."""
    from dataclasses import replace

    from issuesmith.andon import Andon, raise_andon
    from issuesmith.config import reset_config_cache
    from issuesmith.ops.labels import project_issue
    from issuesmith.projection import IssueState

    client, cfg, store = _policy_forge_env(tmp_path, monkeypatch)
    _original_get_comments = client.get_issue_comments

    def _comments_with_monotonic_times(issue_num: int) -> list[dict]:
        return [
            {
                **row,
                "created_at": f"2026-01-01T00:00:{index + 1:02d}Z",
            }
            for index, row in enumerate(_original_get_comments(issue_num))
        ]

    monkeypatch.setattr(client, "get_issue_comments", _comments_with_monotonic_times)
    metrics = cfg.paths.metrics
    issue = client.issue_create("label removed", "body")
    first = Andon(
        id=f"wf:{issue}:p1:0",
        kind="blocked",
        issue=issue,
        step="p1",
        summary="first id",
        incident=f"andon:{issue}:p1@2026-01-01T00:00:01Z",
    )
    raise_andon(client, first, metrics_path=metrics)
    execute([], store, sinks=[], client=client)

    def clear_andon_labels(st: IssueState) -> IssueState:
        return replace(st, andon_kinds=frozenset())

    project_issue(client, issue, clear_andon_labels)
    execute([], store, sinks=[], client=client)
    closed_first = _closed_rows(metrics)
    assert len(closed_first) == 1
    assert closed_first[0]["reason"] == "label_removed"
    assert closed_first[0]["andon_id"] == first.id

    second = Andon(
        id=f"wf:{issue}:p2:0",
        kind="blocked",
        issue=issue,
        step="p2",
        summary="second id",
        incident=f"andon:{issue}:p2@2026-01-01T00:00:02Z",
    )
    raise_andon(client, second, metrics_path=metrics)
    from issuesmith.andon import _iter_open_andon_issues

    assert list(_iter_open_andon_issues(client))
    execute([], store, sinks=[], client=client)
    project_issue(client, issue, clear_andon_labels)
    assert not list(_iter_open_andon_issues(client))
    execute([], store, sinks=[], client=client)
    closed_all = _closed_rows(metrics)
    assert len(closed_all) == 2
    assert closed_all[-1]["andon_id"] == second.id
    assert closed_all[-1]["reason"] == "label_removed"
    reset_config_cache()
