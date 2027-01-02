"""Behaviour tests for ``evaluate`` and ``execute`` in ``issuesmith.observe.policy``."""

from __future__ import annotations

from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith.andon import AndonRecord, raise_andon
from issuesmith.config import MainHealthConfig, ObserveConfig, get_config
from issuesmith.observe.events import (
    AllEnginesPausedEvent,
    ChainHaltedEvent,
    DagTerminatedEvent,
    GitHubApiLowEvent,
    GitHubApiRecoveredEvent,
    IssueStallEvent,
    LabelDriftEvent,
    MainGreenEvent,
    MainRedEvent,
    ObserveEvent,
    ObserveFailureWatchSeedEvent,
    ObserveLedgerPatchEvent,
    OrphanExecEvent,
    SystemicStepFailureEvent,
    TaskTimeoutEvent,
    UnstartedTaskEvent,
)
from issuesmith.observe.policy import (
    AndonAction,
    HaltAction,
    IssueCommentAction,
    ObserveLedgerPatchAction,
    ReopenIssueAction,
    RemoveRunningLabelAction,
    ResumeAction,
    WaitAction,
    evaluate,
    execute,
)
from issuesmith.queue_store import QueueBlock, QueueStore

KEY = "issuesmith:impl:12:3"


class _Sink:
    """AndonSink test double: records every emitted andon."""

    def __init__(self) -> None:
        self.records: list[AndonRecord] = []

    def emit(self, andon: AndonRecord) -> None:
        self.records.append(andon)


@pytest.fixture(autouse=True)
def _config(tmp_config: Path) -> Path:
    return tmp_config


@pytest.fixture
def store(tmp_path: Path) -> QueueStore:
    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "queue.lock",
    )


@pytest.fixture
def sink() -> _Sink:
    return _Sink()


@pytest.fixture
def forge(tmp_path: Path) -> LocalForge:
    return LocalForge(tmp_path / "forge")


def _dag(**kw) -> DagTerminatedEvent:
    base = dict(issue=12, key=KEY, phase="impl", failed_step="impl", failed_uuid="u1")
    base.update(kw)
    return DagTerminatedEvent(**base)


def _unstarted(**kw) -> UnstartedTaskEvent:
    base = dict(issue=12, key=KEY, step="impl", uuid="u9", issue_state="OPEN")
    base.update(kw)
    return UnstartedTaskEvent(**base)


def _eval(*events: ObserveEvent, config: ObserveConfig | None = None):
    return evaluate(list(events), config or ObserveConfig())


def _types(actions) -> list[type]:
    return [type(a) for a in actions]


def _only(actions, cls):
    found = [a for a in actions if isinstance(a, cls)]
    assert len(found) == 1
    return found[0]


def _blocks(store: QueueStore) -> list[tuple[str, str]]:
    return [(b.scope, b.kind) for b in store.snapshot().blocks]


# ---------------------------------------------------------------------------
# 1. Terminated DAG
# ---------------------------------------------------------------------------


def test_dag_terminated_open_issue_removes_label_then_andon():
    actions = _eval(_dag(issue_state="OPEN"))
    assert _types(actions) == [RemoveRunningLabelAction, AndonAction]
    assert actions[0] == RemoveRunningLabelAction(issue=12, phase="impl")
    andon = actions[1]
    assert andon.kind == "blocked"
    assert andon.issue == 12
    assert andon.key == "dag_terminated:issuesmith:impl:12"
    assert andon.summary.endswith("; running label removed")


def test_dag_terminated_closed_issue_keeps_label_and_summary():
    actions = _eval(_dag(issue_state="CLOSED"))
    assert _types(actions) == [AndonAction]
    assert not actions[0].summary.endswith("; running label removed")


def test_dag_terminated_namespace_gives_only_andon():
    actions = _eval(_dag(namespace="other", issue_state="OPEN"))
    assert _types(actions) == [AndonAction]
    assert actions[0].namespace == "other"


def test_dag_terminated_key_without_generation_is_kept():
    andon = _only(_eval(_dag(key="a:b", issue_state="CLOSED")), AndonAction)
    assert andon.key == "dag_terminated:a:b"


def test_dag_terminated_needs_reopen_order():
    actions = _eval(
        _dag(needs_reopen=True, issue_state="CLOSED", closed_at="t", mark_seen=False)
    )
    assert _types(actions) == [
        IssueCommentAction,
        ReopenIssueAction,
        AndonAction,
        ObserveLedgerPatchAction,
    ]
    assert actions[1] == ReopenIssueAction(issue=12)
    assert actions[3] == ObserveLedgerPatchAction(reopened_add=("12:impl",))
    assert actions[0].issue == 12 and actions[0].body


def test_dag_terminated_needs_reopen_marks_seen_last():
    actions = _eval(_dag(needs_reopen=True, mark_seen=True))
    assert actions[-1] == ObserveLedgerPatchAction(seen_add=("u1",))
    assert actions[-2] == ObserveLedgerPatchAction(reopened_add=("12:impl",))


def test_dag_terminated_reopen_guard_comments_only():
    actions = _eval(_dag(reopen_guard=True, needs_reopen=True))
    assert _types(actions) == [IssueCommentAction]


def test_dag_terminated_reopen_guard_marks_seen():
    actions = _eval(_dag(reopen_guard=True, mark_seen=True))
    assert _types(actions) == [IssueCommentAction, ObserveLedgerPatchAction]
    assert actions[1].seen_add == ("u1",)


@pytest.mark.parametrize("flag", ["not_planned", "suppress_andon"])
def test_dag_terminated_suppressed_marks_seen_only(flag):
    actions = _eval(_dag(**{flag: True, "mark_seen": True}))
    assert actions == [ObserveLedgerPatchAction(seen_add=("u1",))]


@pytest.mark.parametrize("flag", ["not_planned", "suppress_andon"])
def test_dag_terminated_suppressed_without_mark_seen_is_empty(flag):
    assert _eval(_dag(**{flag: True})) == []


def test_dag_terminated_sync_only_suppressed_gives_no_andon():
    assert _eval(_dag(sync_only=True, suppress_andon=True, suppressed_by="a-1")) == []


def test_dag_terminated_sync_only_open_removes_label():
    actions = _eval(_dag(sync_only=True))
    assert _types(actions) == [RemoveRunningLabelAction, AndonAction]
    assert actions[1].summary.endswith("; running label removed")


def test_dag_terminated_sync_only_namespace_andon_only():
    actions = _eval(_dag(sync_only=True, namespace="other"))
    assert _types(actions) == [AndonAction]


def test_dag_terminated_facts_and_incident():
    andon = _only(
        _eval(
            _dag(
                result_reason="boom",
                failure_class="timeout",
                stderr_tail="tail",
                result_code="R-1",
            )
        ),
        AndonAction,
    )
    assert andon.facts["result_reason"] == "boom"
    assert andon.facts["failure_class"] == "timeout"
    assert andon.facts["stderr_tail"] == "tail"
    assert andon.facts["result_code"] == "R-1"
    assert andon.facts["failed_step"] == "impl"
    assert andon.rule_id == "R-1"
    assert andon.incident == "task:u1"
    assert "boom" in andon.summary


def test_dag_terminated_without_uuid_has_no_incident():
    andon = _only(_eval(_dag(failed_uuid="", issue_state="CLOSED")), AndonAction)
    assert andon.incident == ""
    assert "result_code" not in andon.facts


# ---------------------------------------------------------------------------
# 2. Unstarted task
# ---------------------------------------------------------------------------


def test_unstarted_open_task_gives_one_andon():
    actions = _eval(_unstarted())
    assert _types(actions) == [AndonAction]
    assert actions[0].kind == "blocked"
    assert actions[0].key == "unstarted:u9"
    assert actions[0].issue == 12


def test_unstarted_not_planned_gives_nothing():
    assert _eval(_unstarted(not_planned=True)) == []


def test_unstarted_reopen_guard_comments_only():
    assert _types(_eval(_unstarted(reopen_guard=True))) == [IssueCommentAction]


def test_unstarted_needs_reopen_order():
    actions = _eval(_unstarted(needs_reopen=True, namespace="other"))
    assert _types(actions) == [
        IssueCommentAction,
        ReopenIssueAction,
        AndonAction,
        ObserveLedgerPatchAction,
    ]
    assert actions[3] == ObserveLedgerPatchAction(reopened_add=("12:impl",))


# ---------------------------------------------------------------------------
# 3. Main health
# ---------------------------------------------------------------------------

_RED = MainRedEvent(sha="a" * 40, reason="tests failed", failing=("t1", "t2"))


def _health(tmp_path: Path, **kw) -> ObserveConfig:
    return ObserveConfig(
        main_health=MainHealthConfig(worktree=tmp_path, command=("true",), **kw)
    )


@pytest.mark.parametrize("variant", ["unset", "halt"])
def test_main_red_halts_develop(tmp_path, variant):
    config = ObserveConfig() if variant == "unset" else _health(tmp_path, halt_on_red=True)
    actions = _eval(_RED, config=config)
    assert _types(actions) == [HaltAction, AndonAction]
    assert actions[0].scope == "phase:develop"
    assert actions[0].event_kind == "main_red"
    assert actions[1].kind == "broken"
    assert actions[1].key == "main_red"
    assert "t1, t2" in actions[1].evidence


def test_main_red_halts_phase_of_done_step(tmp_config, monkeypatch):
    from issuesmith import config as config_mod

    text = tmp_config.read_text().replace("done_step: merge", "done_step: design")
    tmp_config.write_text(text)
    config_mod.reset_config_cache()
    actions = _eval(_RED)
    assert _types(actions) == [HaltAction, AndonAction]
    assert actions[0].scope == "phase:design"
    assert actions[0].event_kind == "main_red"


def test_main_red_without_halt_phase_raises_andon_not_halt(monkeypatch, store, sink):
    import issuesmith.projection as projection

    monkeypatch.setattr(projection, "phase_for_step", lambda step, cfg: None)
    actions = _eval(_RED)
    assert HaltAction not in _types(actions)
    andon = next(a for a in actions if getattr(a, "key", "") == "main_red_halt_phase")
    assert "metrics.done_step" in andon.summary
    execute(actions, store, [sink])
    assert _blocks(store) == []
    assert {r.id for r in sink.records} >= {andon.andon_id}


def test_main_red_without_halt_on_red_resumes(tmp_path):
    actions = _eval(_RED, config=_health(tmp_path, halt_on_red=False))
    assert _types(actions) == [ResumeAction, AndonAction]
    assert actions[0].event_kind == "main_red"
    assert actions[1].kind == "broken"


def test_main_green_resumes_main_red():
    actions = _eval(MainGreenEvent(sha="b" * 40))
    assert actions == [ResumeAction(reason=actions[0].reason, event_kind="main_red")]


def test_main_green_removes_only_main_red_blocks(store, sink):
    execute(_eval(_RED, SystemicStepFailureEvent(step="no-such-step", failure_class="f")), store, [sink])
    assert sorted(_blocks(store)) == [
        ("all", "systemic_step_failure"),
        ("phase:develop", "main_red"),
    ]
    execute(_eval(MainGreenEvent(sha="b" * 40)), store, [sink])
    assert _blocks(store) == [("all", "systemic_step_failure")]


def test_resume_without_kind_clears_all_blocks(store, sink):
    store.add_block(
        QueueBlock(scope="all", kind="x", reason="r", until=None, set_by="observe")
    )
    execute([ResumeAction(reason="all clear")], store, [sink])
    assert _blocks(store) == []


# ---------------------------------------------------------------------------
# 4. Unknown and wait-only events
# ---------------------------------------------------------------------------


def test_unknown_event_waits():
    assert _eval(ObserveEvent(kind="something_new")) == [
        WaitAction(reason="unknown event: something_new")
    ]


@pytest.mark.parametrize(
    "event",
    [
        IssueStallEvent(issue=3, phase="impl", minutes=40),
        OrphanExecEvent(uuid="u", issue=None),
        OrphanExecEvent(uuid="u", issue=4),
        LabelDriftEvent(issue=3, add=("a",), remove=("b",)),
        AllEnginesPausedEvent(roles=("impl",)),
    ],
)
def test_wait_only_events(event, store, sink):
    actions = _eval(event)
    assert _types(actions) == [WaitAction]
    assert actions[0].reason
    execute(actions, store, [sink])
    assert sink.records == []
    assert _blocks(store) == []


# ---------------------------------------------------------------------------
# Other event mappings
# ---------------------------------------------------------------------------


def test_systemic_failure_at_phase_entry_step_halts_phase():
    entry = get_config().phases[0]
    actions = _eval(
        SystemicStepFailureEvent(step=entry.entry_step, failure_class="f", issues=(5, 6))
    )
    assert actions[0].scope == f"phase:{entry.name}"
    assert actions[0].event_kind == "systemic_step_failure"
    assert actions[1].kind == "broken"
    assert actions[1].issue == 5
    assert actions[1].key == f"systemic:{entry.entry_step}:f"


def test_systemic_failure_at_other_step_halts_all():
    actions = _eval(SystemicStepFailureEvent(step="no-such-step", failure_class="f"))
    assert actions[0].scope == "all"
    assert actions[1].issue == 0


@pytest.mark.parametrize(
    ("event", "kind", "key", "issue"),
    [
        (ChainHaltedEvent(parent=8, reason="r"), "blocked", "chain_halted", 8),
        (TaskTimeoutEvent(uuid="u", elapsed=90), "blocked", "timeout:u", 0),
        (GitHubApiLowEvent(remaining=5), "blocked", "github_api_low", 0),
        (GitHubApiRecoveredEvent(), "recovered", "github_api_recovered", 0),
    ],
)
def test_single_andon_events(event, kind, key, issue):
    andon = _only(_eval(event), AndonAction)
    assert (andon.kind, andon.key, andon.issue) == (kind, key, issue)


def test_ledger_events_map_to_patch_actions():
    seed = ObserveFailureWatchSeedEvent(watch_since="t0", failed_uuids=("a", "b"))
    patch = ObserveLedgerPatchEvent(
        watch_since="t1",
        seen_add=("a",),
        seen_remove=("b",),
        reopened_add=("1:s",),
        unstarted_set=(("k", "t"),),
        unstarted_remove=("z",),
    )
    assert _eval(seed) == [ObserveLedgerPatchAction(watch_since="t0", seen_add=("a", "b"))]
    assert _eval(patch) == [
        ObserveLedgerPatchAction(
            watch_since="t1",
            seen_add=("a",),
            seen_remove=("b",),
            reopened_add=("1:s",),
            unstarted_set=(("k", "t"),),
            unstarted_remove=("z",),
        )
    ]


# ---------------------------------------------------------------------------
# 5. Raised once per occurrence
# ---------------------------------------------------------------------------

_ANDON = AndonAction(kind="blocked", issue=0, summary="s", key="k")


def test_andon_emitted_once_per_occurrence(store, sink):
    execute([_ANDON], store, [sink])
    execute([_ANDON], store, [sink])
    assert [r.id for r in sink.records] == [_ANDON.andon_id]
    assert sink.records[0].kind == "blocked"
    assert sink.records[0].step == "observe"


def test_andon_raised_again_after_condition_clears(store, sink):
    execute([_ANDON], store, [sink])
    execute([], store, [sink])
    execute([_ANDON], store, [sink])
    assert len(sink.records) == 2


def test_issueless_andon_is_stored_until_its_condition_clears(store, sink):
    recovered = AndonAction(kind="recovered", key="github_api_recovered")
    execute([_ANDON, recovered], store, [sink])
    assert [r.id for r in sink.records] == [_ANDON.andon_id]
    stored = store.observe_open_andons()
    assert [(e["id"], e["kind"], e["summary"]) for e in stored] == [
        (_ANDON.andon_id, "blocked", "s")
    ]
    first_raised = stored[0]["raised_at"]
    execute([AndonAction(kind="blocked", summary="t", key="k")], store, [sink])
    assert store.observe_open_andons()[0]["raised_at"] == first_raised
    assert store.observe_open_andons()[0]["summary"] == "t"
    execute([], store, [sink])
    assert store.observe_open_andons() == []


def test_state_without_open_andons_key_loads(store):
    store.state_path.write_text('{"observe_andons": ["a"]}', encoding="utf-8")
    assert store.observe_open_andons() == []


def test_andon_record_carries_action_fields(store, sink):
    action = AndonAction(
        kind="blocked",
        summary="s",
        key="k",
        rule_id="R",
        namespace="ns",
        facts={"a": 1},
        incident="task:x",
    )
    execute([action], store, [sink])
    rec = sink.records[0]
    assert (rec.rule_id, rec.namespace, rec.facts, rec.incident) == (
        "R",
        "ns",
        {"a": 1},
        "task:x",
    )


def test_failing_sink_does_not_stop_other_sinks(store, sink):
    class Broken:
        def emit(self, andon):
            raise RuntimeError("down")

    execute([_ANDON], store, [Broken(), sink])
    assert len(sink.records) == 1


def test_andon_for_issue_goes_through_forge(store, sink, forge, tmp_path):
    number = forge.issue_create("t", "b")
    action = AndonAction(kind="blocked", issue=number, summary="s", key="k")
    execute([action], store, [sink], client=forge)
    assert len(forge.get_issue_comments(number)) == 1


# ---------------------------------------------------------------------------
# 6. Pipeline andon suppression
# ---------------------------------------------------------------------------


def _dag_andon(issue: int) -> AndonAction:
    return AndonAction(
        kind="blocked", issue=issue, summary="s", key="dag_terminated:issuesmith:impl:1"
    )


def _post_pipeline_andon(forge: LocalForge, number: int, tmp_path: Path) -> None:
    andon = AndonRecord(
        id=f"issuesmith:{number}:impl:0",
        kind="blocked",
        issue=number,
        step="impl",
        summary="pipeline",
    )
    raise_andon(forge, andon, metrics_path=tmp_path / "metrics.jsonl")


def _andon_comment_count(forge: LocalForge, number: int) -> int:
    return sum("```andon" in c["body"] for c in forge.get_issue_comments(number))


def test_dag_andon_suppressed_when_pipeline_andon_open(store, sink, forge, tmp_path):
    number = forge.issue_create("t", "b")
    _post_pipeline_andon(forge, number, tmp_path)
    assert _andon_comment_count(forge, number) == 1
    execute([_dag_andon(number)], store, [sink], client=forge)
    assert _andon_comment_count(forge, number) == 1
    assert sink.records == []


def test_dag_andon_for_other_issue_still_posted(store, sink, forge, tmp_path):
    first = forge.issue_create("t", "b")
    other = forge.issue_create("o", "b")
    _post_pipeline_andon(forge, first, tmp_path)
    execute([_dag_andon(other)], store, [sink], client=forge)
    assert _andon_comment_count(forge, other) == 1
    assert _andon_comment_count(forge, first) == 1


def test_non_dag_andon_not_suppressed_by_pipeline_andon(store, sink, forge, tmp_path):
    number = forge.issue_create("t", "b")
    _post_pipeline_andon(forge, number, tmp_path)
    action = AndonAction(kind="blocked", issue=number, summary="s", key="unstarted:u")
    execute([action], store, [sink], client=forge)
    assert _andon_comment_count(forge, number) == 2


def test_suppressed_dag_andon_stays_known_when_it_clears(store, sink, forge, tmp_path):
    number = forge.issue_create("t", "b")
    _post_pipeline_andon(forge, number, tmp_path)
    action = _dag_andon(number)
    execute([action], store, [sink], client=forge)
    execute([], store, [sink], client=forge)
    # The dag_terminated andon stays suppressed while the pipeline andon is open.
    execute([action], store, [sink], client=forge)
    assert _andon_comment_count(forge, number) == 1


# ---------------------------------------------------------------------------
# execute with a client
# ---------------------------------------------------------------------------


def test_comment_and_reopen_reach_forge(store, sink, forge):
    number = forge.issue_create("t", "b")
    forge.issue_close(number)
    execute(
        [IssueCommentAction(issue=number, body="hello"), ReopenIssueAction(issue=number)],
        store,
        [sink],
        client=forge,
    )
    assert [c["body"] for c in forge.get_issue_comments(number)] == ["hello"]
    assert forge.issue_get(number)["state"].upper() == "OPEN"


def test_comment_and_reopen_without_client_are_noops(store, sink):
    execute(
        [IssueCommentAction(issue=1, body="x"), ReopenIssueAction(issue=1)], store, [sink]
    )
    assert _blocks(store) == []


def test_forge_errors_are_swallowed(store, sink, forge):
    execute(
        [ReopenIssueAction(issue=9999), IssueCommentAction(issue=9999, body="x")],
        store,
        [sink],
        client=forge,
    )


def test_ledger_patch_reaches_store(store, sink):
    execute(
        [
            ObserveLedgerPatchAction(
                watch_since="t0",
                seen_add=("u1",),
                reopened_add=("12:impl",),
                unstarted_set=(("k", "t"),),
            )
        ],
        store,
        [sink],
    )
    snap = store.snapshot()
    assert snap.observe_failure_watch_since == "t0"
    assert snap.observe_failure_seen == ("u1",)
    assert snap.observe_reopened == ("12:impl",)
    assert snap.observe_unstarted_first_seen == (("k", "t"),)
    execute([ObserveLedgerPatchAction(seen_remove=("u1",))], store, [sink])
    assert store.snapshot().observe_failure_seen == ()


def test_remove_running_label_without_client_is_noop(store, sink):
    execute([RemoveRunningLabelAction(issue=1, phase="impl")], store, [sink])
    assert _blocks(store) == []


def test_dag_andon_resolution_deferred_without_dag_state(store, sink, forge):
    number = forge.issue_create("t", "b")
    action = AndonAction(
        kind="blocked", issue=number, summary="s", key="dag_terminated:issuesmith:impl:1"
    )
    execute([action], store, [sink], client=forge)
    assert action.andon_id in store._load_state_unlocked()["observe_andons"]
    execute([], store, [sink], client=forge)
    assert action.andon_id in store._load_state_unlocked()["observe_andons"]


def test_other_andon_resolution_is_forgotten(store, sink, forge):
    number = forge.issue_create("t", "b")
    action = AndonAction(kind="blocked", issue=number, summary="s", key="unstarted:u")
    execute([action], store, [sink], client=forge)
    execute([], store, [sink], client=forge)
    assert store._load_state_unlocked()["observe_andons"] == []


# ---------------------------------------------------------------------------
# 7. Once-only semantics
# ---------------------------------------------------------------------------


class _FlakyClient:
    """Forge double whose first ``fail`` comment/andon calls raise."""

    def __init__(self, forge: LocalForge, fail: int = 1) -> None:
        self._forge = forge
        self.fail = fail

    def __getattr__(self, name):
        return getattr(self._forge, name)

    def issue_comment(self, number, body):
        if self.fail > 0:
            self.fail -= 1
            raise RuntimeError("forge down")
        return self._forge.issue_comment(number, body)


def _guard_comments(forge: LocalForge, number: int) -> int:
    return sum("already reopened" in c["body"] for c in forge.get_issue_comments(number))


def test_failed_andon_is_retried_and_uuid_seen_only_after_raise(store, sink, forge):
    number = forge.issue_create("t", "b")
    client = _FlakyClient(forge)
    event = _dag(issue=number, issue_state="CLOSED", mark_seen=True, namespace="ns")
    execute(_eval(event), store, [sink], client=client)
    assert _andon_comment_count(forge, number) == 0
    assert "u1" not in store.snapshot().observe_failure_seen
    execute(_eval(event), store, [sink], client=client)
    assert _andon_comment_count(forge, number) == 1
    assert "u1" in store.snapshot().observe_failure_seen


def test_successful_andon_posted_once_and_seen_immediately(store, sink, forge):
    number = forge.issue_create("t", "b")
    event = _dag(issue=number, issue_state="CLOSED", mark_seen=True, namespace="ns")
    execute(_eval(event), store, [sink], client=forge)
    assert "u1" in store.snapshot().observe_failure_seen
    execute(_eval(event), store, [sink], client=forge)
    assert _andon_comment_count(forge, number) == 1


def test_unstarted_reopen_guard_comment_posted_once(store, sink, forge):
    number = forge.issue_create("t", "b")
    event = _unstarted(issue=number, issue_state="CLOSED", reopen_guard=True)
    execute(_eval(event), store, [sink], client=forge)
    execute(_eval(event), store, [sink], client=forge)
    assert _guard_comments(forge, number) == 1
    assert "u9" in store.snapshot().observe_guard_commented


def test_unstarted_reopen_guard_failed_comment_is_retried(store, sink, forge):
    number = forge.issue_create("t", "b")
    client = _FlakyClient(forge)
    event = _unstarted(issue=number, issue_state="CLOSED", reopen_guard=True)
    execute(_eval(event), store, [sink], client=client)
    assert store.snapshot().observe_guard_commented == ()
    execute(_eval(event), store, [sink], client=client)
    assert _guard_comments(forge, number) == 1


def test_dag_reopen_guard_comment_not_tracked_by_guard_ledger(store, sink, forge):
    number = forge.issue_create("t", "b")
    event = _dag(issue=number, reopen_guard=True, mark_seen=True)
    actions = _eval(event)
    assert actions[1] == ObserveLedgerPatchAction(seen_add=("u1",))
    execute(actions, store, [sink], client=forge)
    assert _guard_comments(forge, number) == 1
    assert store.snapshot().observe_guard_commented == ()
    assert store.snapshot().observe_failure_seen == ("u1",)
