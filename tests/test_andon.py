"""Unit tests for issuesmith.andon — Andon dataclass, serialize/parse, raise/list/answer."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.andon import (
    Andon,
    answer,
    from_comment,
    list_open,
    raise_andon,
    to_comment,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_andon(
    *,
    andon_id: str = "myflow:42:cp2:0",
    kind: str = "decision",
    issue: int = 42,
    step: str = "cp2",
    summary: str = "Should we proceed?",
    evidence: str = "test evidence",
    options: list[str] | None = None,
    default: str = "yes",
    mention: str = "@sumipan",
) -> Andon:
    return Andon(
        id=andon_id,
        kind=kind,
        issue=issue,
        step=step,
        summary=summary,
        evidence=evidence,
        options=options if options is not None else ["yes", "no"],
        default=default,
        mention=mention,
    )


class RecordingForgeClient:
    """Records forge issue_comment / issue_update calls for behaviour assertions."""

    def __init__(
        self,
        *,
        comments: list[dict] | None = None,
        issues: list[dict] | None = None,
        labels: list | None = None,
        open_prs: list[dict] | None = None,
    ) -> None:
        self.issue_comments: list[tuple[int, str]] = []
        self.issue_updates: list[tuple[int, dict]] = []
        self.get_issue_comments_calls: list[int] = []
        self.api_requests: list[tuple[str, dict]] = []
        self.issue_closes: list[tuple[int, str]] = []
        self.pr_list_calls: list[dict] = []
        self._stored_comments = comments or []
        self._issues = issues or []
        self._open_prs = open_prs or []
        self.issue_get = MagicMock(return_value={"labels": labels or []})
        self._api_request_raises: BaseException | None = None

    def issue_comment(self, issue: int, body: str) -> dict:
        self.issue_comments.append((issue, body))
        return {"id": 999, "body": body}

    def get_issue_comments(self, issue: int) -> list[dict]:
        self.get_issue_comments_calls.append(issue)
        return self._stored_comments

    def list_issues(self, **kwargs):
        return self._issues

    def issue_update(self, issue: int, **kwargs) -> dict:
        self.issue_updates.append((issue, kwargs))
        return {}

    def pr_list(self, **kwargs):
        self.pr_list_calls.append(kwargs)
        return list(self._open_prs)

    def api_request(self, path: str, **kwargs):
        if self._api_request_raises is not None:
            raise self._api_request_raises
        self.api_requests.append((path, kwargs))
        return {}

    def issue_close(self, number: int, *, reason: str = "completed") -> None:
        self.issue_closes.append((number, reason))


class RecordingSink:
    def __init__(self) -> None:
        self.emitted: list[Andon] = []

    def emit(self, andon: Andon) -> None:
        self.emitted.append(andon)


def _fake_client(
    *,
    comments: list[dict] | None = None,
    issues: list[dict] | None = None,
    labels: list | None = None,
) -> RecordingForgeClient:
    return RecordingForgeClient(comments=comments, issues=issues, labels=labels)


# ---------------------------------------------------------------------------
# Andon dataclass — basic construction
# ---------------------------------------------------------------------------

def test_andon_kind_blocked():
    a = _make_andon(kind="blocked")
    assert a.kind == "blocked"


def test_andon_kind_broken():
    a = _make_andon(kind="broken")
    assert a.kind == "broken"


# ---------------------------------------------------------------------------
# Serialize / parse (to_comment / from_comment)
# ---------------------------------------------------------------------------

def test_to_comment_returns_string():
    a = _make_andon()
    body = to_comment(a)
    assert isinstance(body, str)


def test_to_comment_contains_andon_fence():
    a = _make_andon()
    body = to_comment(a)
    assert "```andon" in body


def test_to_comment_contains_id():
    a = _make_andon()
    body = to_comment(a)
    assert "myflow:42:cp2:0" in body


def test_to_comment_contains_kind():
    a = _make_andon()
    body = to_comment(a)
    assert "decision" in body


def test_to_comment_omits_empty_namespace():
    a = _make_andon()
    assert "namespace:" not in to_comment(a)


def test_from_comment_without_namespace_defaults_empty():
    legacy = to_comment(_make_andon())
    parsed = from_comment(legacy)
    assert parsed is not None
    assert parsed.namespace == ""


def test_from_comment_no_andon_block():
    assert from_comment("just a regular comment") is None


def test_from_comment_empty_body():
    assert from_comment("") is None


def test_from_comment_other_fence():
    assert from_comment("```yaml\nfoo: bar\n```") is None


def test_round_trip_options_empty():
    a = _make_andon(options=[])
    body = to_comment(a)
    parsed = from_comment(body)
    assert parsed is not None
    assert parsed.options == []


_FENCED_TEXT = "Review output:\n```python\nx = 1\n\ny = 2\n```\nDone"


def test_from_comment_round_trips_fenced_summary_and_evidence():
    """refs #7639 AC-1."""
    a = _make_andon(summary=_FENCED_TEXT, evidence=_FENCED_TEXT)
    parsed = from_comment(to_comment(a))
    assert parsed is not None
    assert parsed.id == a.id
    assert parsed.summary == a.summary
    assert parsed.evidence == a.evidence


# ---------------------------------------------------------------------------
# raise_andon
# ---------------------------------------------------------------------------

def _ns() -> str:
    from issuesmith.config import get_config
    return get_config().label_namespace


# ---------------------------------------------------------------------------
# list_open
# ---------------------------------------------------------------------------

def test_list_open_returns_empty_when_no_issues():
    client = _fake_client(issues=[])
    with patch("issuesmith.andon._andon_label_kinds", return_value=["decision", "blocked", "broken"]):
        result = list_open(client)
    assert result == []


def test_list_open_includes_andon_with_fenced_summary(local_client, tmp_path):
    """refs #7639 AC-2."""
    number = local_client.issue_create("andon fenced summary", "body")
    a = _make_andon(
        andon_id=f"wf:{number}:cp2:0",
        issue=number,
        summary=_FENCED_TEXT,
        options=["resume", "reject"],
        default="resume",
    )
    raise_andon(local_client, a, metrics_path=tmp_path / "metrics.jsonl")
    assert a.id in [x.id for x in list_open(local_client)]


def test_list_open_skips_comments_without_andon_block():
    client = _fake_client(
        issues=[{"number": 5}],
        comments=[{"body": "regular comment", "id": 1}],
    )
    with patch("issuesmith.andon._iter_open_andon_issues") as mock_iter:
        mock_iter.return_value = iter([{"number": 5}])
        client._stored_comments = [{"body": "regular comment", "id": 1}]
        result = list_open(client)
    assert result == []


# ---------------------------------------------------------------------------
# answer
# ---------------------------------------------------------------------------

def test_answer_rejects_unknown_answered_by(tmp_path):
    client = _fake_client()
    mfile = tmp_path / "metrics.jsonl"
    with pytest.raises(ValueError):
        answer(client, "wf:15:s:0", "handoff", metrics_path=mfile, answered_by="robot")
    assert not mfile.exists()
    assert client.issue_comments == []


def test_answer_raises_if_andon_not_found():
    client = _fake_client(comments=[{"body": "no andon here", "id": 1}])
    with (
        patch("issuesmith.andon._iter_open_andon_issues") as mock_iter,
    ):
        mock_iter.return_value = iter([{"number": 5}])
        client._stored_comments = [{"body": "no andon here", "id": 1}]
        with pytest.raises(KeyError):
            answer(client, "wf:5:s:0", "yes")


# ---------------------------------------------------------------------------
# AndonSink protocol
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# CLI via __main__
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# LocalForge round trip: list_open_records / note / answer (nexus #3678)
# ---------------------------------------------------------------------------

@pytest.fixture
def local_client(tmp_path, monkeypatch):
    import yaml
    from ghdag.forge import get_forge

    from issuesmith.config import reset_config_cache

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    yield get_forge()
    reset_config_cache()


def _raise_local(client, tmp_path, *, andon_id_suffix: str = "cp2:0", number: int | None = None) -> Andon:
    if number is None:
        number = client.issue_create("andon target", "body")
    a = _make_andon(
        andon_id=f"wf:{number}:{andon_id_suffix}",
        issue=number,
        options=["resume", "reject"],
        default="resume",
    )
    raise_andon(client, a, metrics_path=tmp_path / "metrics.jsonl")
    return a


def test_note_does_not_touch_labels(local_client, tmp_path):
    from issuesmith.andon import note

    a = _raise_local(local_client, tmp_path)
    with patch.object(local_client, "issue_update") as mock_update:
        note(local_client, a.id, "asked", "yes")
    mock_update.assert_not_called()


def test_answered_andon_excluded_when_sibling_is_open(local_client, tmp_path):
    from issuesmith.andon import list_open_records

    first = _raise_local(local_client, tmp_path, andon_id_suffix="cp2:0")
    second = _raise_local(local_client, tmp_path, andon_id_suffix="cp2:1", number=first.issue)
    with patch("issuesmith.andon._call_resume_hook"):
        answer(local_client, first.id, "resume", metrics_path=tmp_path / "metrics.jsonl")
    # answer() removed the shared label; put it back so the Issue is still listed.
    local_client.issue_update(first.issue, labels_add=[f"{_ns()}:andon-decision"])

    assert [x.id for x in list_open(local_client)] == [second.id]
    assert [r["id"] for r in list_open_records(local_client)] == [second.id]


def test_note_unknown_id_raises_key_error(local_client, tmp_path):
    from issuesmith.andon import note

    a = _raise_local(local_client, tmp_path)
    before = len(local_client.get_issue_comments(a.issue))
    with pytest.raises(KeyError):
        note(local_client, "wf:999:cp2:0", "asked", "yes")
    assert len(local_client.get_issue_comments(a.issue)) == before


def test_note_empty_key_raises_value_error(local_client, tmp_path):
    from issuesmith.andon import note

    a = _raise_local(local_client, tmp_path)
    before = len(local_client.get_issue_comments(a.issue))
    with pytest.raises(ValueError):
        note(local_client, a.id, "", "yes")
    assert len(local_client.get_issue_comments(a.issue)) == before


def test_andon_label_kinds_come_from_contract():
    from issuesmith.andon import _andon_label_kinds
    from issuesmith.contract import ANDON_KINDS

    assert _andon_label_kinds() == list(ANDON_KINDS)


def test_parse_note_round_trips_fenced_value():
    """refs #7639 AC-3."""
    from issuesmith.andon import _note_comment, _parse_note

    andon_id = "wf:1:cp2:0"
    body = _note_comment(andon_id, "review", _FENCED_TEXT)
    parsed = _parse_note(body)
    assert parsed == (andon_id, "review", _FENCED_TEXT)


# ---------------------------------------------------------------------------
# raise_andon drops queue tracking for stopped issues (#7464)
# ---------------------------------------------------------------------------

def _tmp_store(tmp_path):
    from issuesmith.queue_store import QueueStore

    return QueueStore(
        queue_path=tmp_path / "queue.jsonl",
        state_path=tmp_path / "state.json",
        lock_path=tmp_path / "lock",
    )


@pytest.mark.parametrize("fail_on", ["init", "drop"])
def test_raise_andon_continues_when_queue_store_fails(tmp_path, caplog, fail_on):
    client = _fake_client()
    sink = RecordingSink()
    a = _make_andon(issue=10, kind="blocked")
    mfile = tmp_path / "metrics.jsonl"
    if fail_on == "init":
        store_patch = patch("issuesmith.andon.QueueStore", side_effect=OSError("boom"))
    else:
        broken = MagicMock()
        broken.drop_stopped_issue.side_effect = OSError("boom")
        store_patch = patch("issuesmith.andon.QueueStore", return_value=broken)
    with store_patch, caplog.at_level("WARNING", logger="issuesmith.andon"):
        raise_andon(client, a, sinks=[sink], metrics_path=mfile)
    warnings = [r for r in caplog.records if r.name == "issuesmith.andon"]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"
    assert warnings[0].exc_info is not None
    assert len(client.issue_comments) == 1
    assert len(client.issue_updates) == 1
    assert f"{_ns()}:andon-blocked" in client.issue_updates[0][1].get("labels_add", [])
    assert len(sink.emitted) == 1
    assert sink.emitted[0].id == a.id
    assert json.loads(mfile.read_text().strip())["event"] == "andon_raised"


def test_raise_andon_drops_stopped_issue(tmp_path):
    from issuesmith.andon import raise_andon

    store = _tmp_store(tmp_path)
    store.add_in_flight(16, "claude")
    a = _make_andon(issue=16, kind="broken", step="p1")
    client = _fake_client()
    with (
        patch("issuesmith.andon.QueueStore", return_value=store),
        patch("issuesmith.andon._write_metrics"),
    ):
        raise_andon(client, a, metrics_path=tmp_path / "m.jsonl")
    snap = store.snapshot()
    assert snap.in_flight == []


# ---------------------------------------------------------------------------
# andon_raised metrics fields (Issue #9038)
# ---------------------------------------------------------------------------


def test_andon_raised_metrics_includes_gate_rule_ids_and_cause(tmp_path):
    """Refs #9038 AC-1."""
    from issuesmith.andon import Andon, raise_andon

    client = _fake_client()
    mfile = tmp_path / "metrics.jsonl"
    andon = Andon(
        id="wf:1:b1:0",
        kind="decision",
        issue=1,
        step="b1",
        summary="design lint",
        rule_id="design_lint.yaml_contract.missing_block",
        facts={
            "failed_step": "b1",
            "trigger": "gate",
            "rule_ids": ["design_lint.yaml_contract.missing_block"],
        },
    )
    with (
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
        patch("issuesmith.andon.project_issue"),
    ):
        raise_andon(client, andon, metrics_path=mfile)
    row = json.loads(mfile.read_text().strip())
    assert row["event"] == "andon_raised"
    assert row["rule_ids"] == ["design_lint.yaml_contract.missing_block"]
    assert row["cause"] == "issue_design"
    assert row["failed_step"] == "b1"
    assert row["trigger"] == "gate"


def test_andon_raised_metrics_includes_observe_dag_terminated_trigger(tmp_path):
    """Refs #9038 AC-2."""
    from issuesmith.andon import Andon, raise_andon

    client = _fake_client()
    mfile = tmp_path / "metrics.jsonl"
    andon = Andon(
        id="wf:1:observe:0",
        kind="blocked",
        issue=1,
        step="observe",
        summary="dag terminated",
        facts={"failed_step": "p1", "trigger": "dag_terminated"},
    )
    with (
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
        patch("issuesmith.andon.project_issue"),
    ):
        raise_andon(client, andon, metrics_path=mfile)
    row = json.loads(mfile.read_text().strip())
    assert row["trigger"] == "dag_terminated"
    assert row["rule_ids"] == []
    assert row["cause"] == "unknown"
    assert "failed_step" in row
    assert row["failed_step"] == "p1"


# ---------------------------------------------------------------------------
# Cause classification and answer actions (Issue #8075)
# ---------------------------------------------------------------------------


def test_transient_rule_yields_agent_may_resume():
    """Refs #8075 AC-1."""
    from issuesmith.andon import Andon, answer_actions, classify_cause

    andon = Andon(
        id="wf:1:p1:0",
        kind="blocked",
        issue=1,
        step="p1",
        summary="interrupted",
        rule_id="tests.interrupted",
        options=[],
    )
    assert classify_cause(andon) == "transient"
    actions = answer_actions(andon, prior_reruns=0)
    assert actions[0]["action"] == "resume_from_p1"
    assert actions[0]["op"] == "resume"
    assert actions[0]["force"] is True
    assert actions[0]["agent_may_answer"] is True
    assert actions[-1]["action"] == "reject"
    assert actions[-1]["op"] == "record"
    assert actions[-1]["agent_may_answer"] is False


def test_issue_design_wins_over_transient_rule_ids():
    """Refs #8075 AC-3."""
    from issuesmith.andon import Andon, answer_actions, classify_cause, fix_kinds_for

    andon = Andon(
        id="wf:1:cp2:0",
        kind="decision",
        issue=1,
        step="cp2",
        summary="scope",
        facts={
            "failed_step": "cp2",
            "trigger": "non_repairable",
            "rule_ids": ["design_lint.yaml_contract", "tests.interrupted"],
        },
    )
    assert classify_cause(andon) == "issue_design"
    actions = answer_actions(andon, prior_reruns=0)
    assert fix_kinds_for(andon, actions) == ["edit_issue"]
    assert all(not a["agent_may_answer"] for a in actions)


def test_review_prefix_and_explicit_empty_rule_ids():
    from issuesmith.andon import Andon, classify_cause

    review = Andon(
        id="wf:1:cp2:0",
        kind="decision",
        issue=1,
        step="cp2",
        summary="review failed",
        rule_id="review.cp2.failed",
    )
    assert classify_cause(review) == "review_failed"

    explicit_empty = Andon(
        id="wf:1:p1:0",
        kind="blocked",
        issue=1,
        step="p1",
        summary="facts take precedence",
        rule_id="tests.interrupted",
        facts={"failed_step": "p1", "rule_ids": []},
    )
    assert classify_cause(explicit_empty) == "unknown"


def test_answer_actions_does_not_invent_reject_for_nonempty_options():
    from issuesmith.andon import Andon, answer_actions

    andon = Andon(
        id="wf:1:p1:0",
        kind="blocked",
        issue=1,
        step="p1",
        summary="",
        options=["retry_later"],
    )
    assert [a["action"] for a in answer_actions(andon)] == [
        "resume_from_p1",
        "retry_later",
    ]


@pytest.mark.parametrize(
    ("facts", "expected_cause", "expected_fix"),
    [
        ({"failure_class": "ENGINE_ENVIRONMENT_ERROR"}, "environment", ["clean_env"]),
        ({"failure_class": "TIMEOUT"}, "transient", None),
        ({"trigger": "gate_error", "rule_ids": []}, "line_defect", ["fix_line"]),
    ],
)
def test_failure_class_and_gate_trigger(facts, expected_cause, expected_fix):
    """Refs #8075 AC-4."""
    from issuesmith.andon import Andon, answer_actions, classify_cause, fix_kinds_for

    base = {"failed_step": "p1", "rule_ids": ["misc.unknown"]}
    andon = Andon(
        id="wf:1:p1:0",
        kind="broken",
        issue=1,
        step="p1",
        summary="s",
        facts={**base, **facts},
    )
    assert classify_cause(andon) == expected_cause
    actions = answer_actions(andon, prior_reruns=0)
    if expected_fix is not None:
        assert fix_kinds_for(andon, actions) == expected_fix


def test_prior_reruns_and_answer_markers(local_client, tmp_path):
    """Refs #8075 AC-5."""
    from issuesmith.andon import (
        Andon,
        answer,
        from_comment,
        list_open_records,
        raise_andon,
        to_comment,
    )

    number = local_client.issue_create("ac5", "body")
    first = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="interrupted",
        rule_id="tests.interrupted",
        facts={"failed_step": "p1", "trigger": "step", "rule_ids": ["tests.interrupted"]},
    )
    raise_andon(local_client, first, metrics_path=tmp_path / "m.jsonl")
    with patch("issuesmith.andon._call_resume_hook"):
        answer(
            local_client,
            first.id,
            "resume_from_p1",
            metrics_path=tmp_path / "m.jsonl",
            answered_by="agent",
        )
    bodies = [str(c.get("body") or "") for c in local_client.get_issue_comments(number)]
    assert any("<!-- andon-answer-action: resume_from_p1 -->" in b for b in bodies)
    assert any("<!-- andon-answered-by: agent -->" in b for b in bodies)

    second = Andon(
        # Dispatch-generated andons reuse the :0 generation for the same step.
        id=first.id,
        kind="blocked",
        issue=number,
        step="p1",
        summary="interrupted again",
        rule_id="tests.interrupted",
        facts={"failed_step": "p1", "trigger": "step", "rule_ids": ["tests.interrupted"]},
    )
    raise_andon(local_client, second, metrics_path=tmp_path / "m.jsonl")
    bodies = [str(c.get("body") or "") for c in local_client.get_issue_comments(number)]
    comment_body = next(b for b in reversed(bodies) if "```andon" in b)
    parsed = from_comment(comment_body)
    assert parsed is not None
    assert parsed.facts == second.facts
    assert "cause: transient" in comment_body
    assert "prior_reruns: 1" in comment_body

    records = list_open_records(local_client)
    second_record = next(r for r in records if r["id"] == second.id)
    assert second_record["prior_reruns"] == 1
    resume = next(a for a in second_record["actions"] if a["action"] == "resume_from_p1")
    assert resume["agent_may_answer"] is False
    assert second_record["fix_kinds"] == ["diagnose"]

    ignore = to_comment(
        Andon(
            id="ignore",
            kind="blocked",
            issue=1,
            step="p1",
            summary="",
            facts=second.facts,
            rule_id="tests.interrupted",
        ),
        prior_reruns=9,
    )
    legacy_roundtrip = from_comment(ignore + "\ncause: stale\nfix_kinds: [stale]")
    assert legacy_roundtrip is not None
    assert legacy_roundtrip.facts == second.facts


# ---------------------------------------------------------------------------
# repeated andon recommendations (#10321)
# ---------------------------------------------------------------------------


def _write_impl_workflow(tmp_path) -> str:
    import yaml

    wf_path = tmp_path / "workflow.yml"
    wf_path.write_text(
        yaml.safe_dump(
            {
                "label_namespace": "issuesmith",
                "handlers": {
                    "impl": {
                        "steps": [
                            {"id": "p0"},
                            {"id": "p1", "depends": "p0"},
                            {"id": "p3", "depends": "p1"},
                            {"id": "cp2", "depends": ["p1", "p3"]},
                            {"id": "m1", "depends": ["cp2", "p3"]},
                        ],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return str(wf_path)


def _andon_client_with_workflow(tmp_path, monkeypatch):
    import yaml
    from ghdag.forge import get_forge

    from issuesmith.config import reset_config_cache

    wf_path = _write_impl_workflow(tmp_path)
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "paths": {"workflow": wf_path}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    return get_forge()


def _m1_checks_andon(issue: int, *, summary: str = "pr checks failed") -> Andon:
    return Andon(
        id=f"wf:{issue}:m1:0",
        kind="blocked",
        issue=issue,
        step="m1",
        summary=summary,
        rule_id="merge.pr_checks_failed",
        facts={
            "failed_step": "m1",
            "trigger": "gate",
            "rule_ids": ["merge.pr_checks_failed"],
        },
    )


def _latest_andon_comment_body(client, issue: int) -> str:
    bodies = [str(c.get("body") or "") for c in client.get_issue_comments(issue)]
    return next(b for b in reversed(bodies) if "```andon" in b)


def _raise_answer_resume(client, andon: Andon, action: str, tmp_path):
    from issuesmith.andon import answer, raise_andon

    raise_andon(client, andon, metrics_path=tmp_path / "m.jsonl")
    with patch("issuesmith.andon._call_resume_hook"):
        answer(client, andon.id, action, metrics_path=tmp_path / "m.jsonl")


def test_first_andon_defaults_to_failed_step(tmp_path, monkeypatch):
    """Refs #10321 AC-1."""
    from issuesmith.andon import list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("m1 andon", "body")
    andon = _m1_checks_andon(number)
    raise_andon(client, andon, metrics_path=tmp_path / "m.jsonl")
    record = next(r for r in list_open_records(client) if r["id"] == andon.id)
    defaults = [a for a in record["actions"] if a.get("source") == "default" and a.get("op") == "resume"]
    assert [a["action"] for a in defaults] == ["resume_from_m1"]
    assert record.get("repeated") is False


def test_repeated_andon_defaults_to_step_before(tmp_path, monkeypatch):
    """Refs #10321 AC-2."""
    from issuesmith.andon import list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("repeat", "body")
    first = _m1_checks_andon(number, summary="first")
    _raise_answer_resume(client, first, "resume_from_m1", tmp_path)
    second = _m1_checks_andon(number, summary="second")
    raise_andon(client, second, metrics_path=tmp_path / "m.jsonl")
    record = next(r for r in list_open_records(client) if r["summary"] == "second")
    actions = record["actions"]
    assert actions[0]["action"] == "resume_from_cp2"
    assert actions[0]["source"] == "default"
    repeated = next(a for a in actions if a["action"] == "resume_from_m1")
    assert repeated["source"] == "repeated"


def test_repeated_andon_comment_says_rerun_did_not_help(tmp_path, monkeypatch):
    """Refs #10321 AC-3."""
    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("comment", "body")
    first = _m1_checks_andon(number)
    _raise_answer_resume(client, first, "resume_from_m1", tmp_path)
    second = _m1_checks_andon(number, summary="again")
    from issuesmith.andon import from_comment, raise_andon

    raise_andon(client, second, metrics_path=tmp_path / "m.jsonl")
    comment_body = _latest_andon_comment_body(client, number)
    assert "resume_from_m1" in comment_body
    assert "resume_from_cp2" in comment_body
    assert comment_body.index("resume_from_cp2") < comment_body.index("```andon")
    parsed = from_comment(comment_body)
    assert parsed is not None
    assert parsed.rule_id == second.rule_id


def test_repeated_andon_record_has_repeated(tmp_path, monkeypatch):
    """Refs #10321 AC-4."""
    from issuesmith.andon import list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("repeated field", "body")
    _raise_answer_resume(client, _m1_checks_andon(number), "resume_from_m1", tmp_path)
    second = _m1_checks_andon(number, summary="second")
    raise_andon(client, second, metrics_path=tmp_path / "m.jsonl")
    comment_body = _latest_andon_comment_body(client, number)
    assert "repeated: true" in comment_body
    record = next(r for r in list_open_records(client) if r["summary"] == "second")
    assert record["repeated"] is True


def test_repeated_andon_not_agent_answerable(tmp_path, monkeypatch):
    """Refs #10321 AC-5."""
    from issuesmith.andon import Andon, answer_actions

    andon = Andon(
        id="wf:1:m1:0",
        kind="blocked",
        issue=1,
        step="m1",
        summary="s",
        rule_id="tests.interrupted",
        facts={"failed_step": "m1", "rule_ids": ["tests.interrupted"]},
    )
    actions = answer_actions(andon, prior_reruns=0, repeats=1)
    assert actions
    assert all(not a.get("agent_may_answer") for a in actions)


def test_other_rule_id_is_not_repeated(tmp_path, monkeypatch):
    """Refs #10321 AC-6."""
    from issuesmith.andon import list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("other rule", "body")
    _raise_answer_resume(client, _m1_checks_andon(number), "resume_from_m1", tmp_path)
    other = Andon(
        id=f"wf:{number}:m1:0",
        kind="blocked",
        issue=number,
        step="m1",
        summary="other rule",
        rule_id="merge.pr_checks_timeout",
        facts={
            "failed_step": "m1",
            "trigger": "gate",
            "rule_ids": ["merge.pr_checks_timeout"],
        },
    )
    raise_andon(client, other, metrics_path=tmp_path / "m.jsonl")
    record = next(r for r in list_open_records(client) if r["rule_id"] == "merge.pr_checks_timeout")
    assert record.get("repeated") is False
    default = next(
        a for a in record["actions"] if a.get("source") == "default" and a.get("op") == "resume"
    )
    assert default["action"] == "resume_from_m1"


def test_second_repeat_has_no_default(tmp_path, monkeypatch):
    """Refs #10321 AC-7."""
    from issuesmith.andon import list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("twice", "body")
    _raise_answer_resume(client, _m1_checks_andon(number, summary="a"), "resume_from_m1", tmp_path)
    _raise_answer_resume(client, _m1_checks_andon(number, summary="b"), "resume_from_cp2", tmp_path)
    third = _m1_checks_andon(number, summary="c")
    raise_andon(client, third, metrics_path=tmp_path / "m.jsonl")
    comment_body = _latest_andon_comment_body(client, number)
    assert "2 time(s) in a row" in comment_body
    record = next(r for r in list_open_records(client) if r["summary"] == "c")
    assert not any(a.get("source") == "default" and a.get("op") == "resume" for a in record["actions"])


def test_repeated_head_step_has_no_default(tmp_path, monkeypatch):
    """Refs #10321 AC-8."""
    from issuesmith.andon import Andon, list_open_records, raise_andon

    client = _andon_client_with_workflow(tmp_path, monkeypatch)
    number = client.issue_create("p0", "body")
    first = Andon(
        id=f"wf:{number}:p0:0",
        kind="blocked",
        issue=number,
        step="p0",
        summary="head",
        rule_id="tests.interrupted",
        facts={"failed_step": "p0", "rule_ids": ["tests.interrupted"]},
    )
    _raise_answer_resume(client, first, "resume_from_p0", tmp_path)
    second = Andon(
        id=first.id,
        kind="blocked",
        issue=number,
        step="p0",
        summary="head again",
        rule_id="tests.interrupted",
        facts={"failed_step": "p0", "rule_ids": ["tests.interrupted"]},
    )
    raise_andon(client, second, metrics_path=tmp_path / "m.jsonl")
    record = next(r for r in list_open_records(client) if r["summary"] == "head again")
    assert not any(a.get("source") == "default" and a.get("op") == "resume" for a in record["actions"])


# ---------------------------------------------------------------------------
# answer reject cleanup (#9558)
# ---------------------------------------------------------------------------


def _client_with_open_andon(
    *,
    issue: int = 100,
    andon_id: str | None = None,
    open_prs: list[dict] | None = None,
) -> tuple[RecordingForgeClient, Andon]:
    andon_id = andon_id or f"wf:{issue}:p1:0"
    andon = _make_andon(
        andon_id=andon_id,
        issue=issue,
        step="p1",
        kind="blocked",
        options=["reject"],
    )
    comment_body = to_comment(andon)
    client = RecordingForgeClient(
        comments=[{"body": comment_body, "id": 1}],
        issues=[{"number": issue}],
        open_prs=open_prs,
    )
    return client, andon


def test_answer_reject_closes_open_pr_with_andon_comment(tmp_path):
    """refs #9558 — open PR is PATCH-closed with an andon id comment."""
    pr_number = 9
    client, andon = _client_with_open_andon(
        open_prs=[{"number": pr_number, "headRefName": "feat/issue-100-abc"}],
    )
    with (
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
    ):
        answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    pr_comments = [body for num, body in client.issue_comments if num == pr_number]
    assert any(andon.id in body and "reject" in body for body in pr_comments)
    assert ("pulls/9", {"method": "PATCH", "fields": {"state": "closed"}}) in client.api_requests


def test_answer_reject_closes_issue_not_planned(tmp_path):
    """refs #9558 — Issue closes with not_planned."""
    client, andon = _client_with_open_andon()
    with (
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
    ):
        answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    assert client.issue_closes == [(100, "not_planned")]


def test_answer_reject_removes_running_and_andon_labels(tmp_path):
    """refs #9558 — running phases and andon kinds are cleared on reject."""
    from issuesmith.projection import IssueState

    client, andon = _client_with_open_andon()
    label_changes: list = []

    def capture(_client, issue_number, change):
        label_changes.append(change)
        return ([], [])

    before = IssueState(
        phases={"p1": "running", "cp2": "done"},
        andon_kinds=frozenset({"blocked", "decision"}),
    )
    with (
        patch("issuesmith.andon.project_issue", side_effect=capture),
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
    ):
        answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    cleanup_change = label_changes[-1]
    after = cleanup_change(before)
    assert "p1" not in after.phases
    assert after.phases.get("cp2") == "done"
    assert after.andon_kinds == frozenset()


def test_answer_reject_drops_issue_from_queue(tmp_path):
    """refs #9558 — queue in_flight and pending requests for the issue are dropped."""
    client, andon = _client_with_open_andon(issue=55)
    store = _tmp_store(tmp_path)
    store.add_in_flight(55, "claude")
    store.enqueue(
        issue=55,
        phase="develop",
        source="test",
        actor_kind="human",
        priority="normal",
        requested_by=["test"],
    )
    with patch("issuesmith.andon.project_issue"):
        with patch("issuesmith.andon.QueueStore", return_value=store):
            answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    snap = store.snapshot()
    assert snap.in_flight == []
    assert not any(r.issue == 55 for r in snap.active_requests)


def test_answer_reject_without_open_pr_closes_issue(tmp_path):
    """refs #9558 — no open PR still closes Issue and clears labels."""
    client, andon = _client_with_open_andon(open_prs=[])
    with (
        patch("issuesmith.andon.project_issue") as mock_project,
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
    ):
        answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    assert client.api_requests == []
    assert client.issue_closes == [(100, "not_planned")]
    assert mock_project.called


def test_answer_reject_continues_when_pr_close_fails(tmp_path):
    """refs #9558 — PR close failure does not block Issue close."""
    client, andon = _client_with_open_andon(
        open_prs=[{"number": 3, "headRefName": "feat/issue-100-x"}],
    )
    client._api_request_raises = RuntimeError("api down")
    with (
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon.QueueStore", return_value=MagicMock()),
    ):
        answer(client, andon.id, "reject", metrics_path=tmp_path / "m.jsonl")
    assert client.issue_closes == [(100, "not_planned")]


@pytest.mark.parametrize(
    "action",
    ["resume", "resume_from_p1", "widen:src/foo.py", "split"],
)
def test_answer_non_reject_does_not_close_pr_or_issue(tmp_path, action):
    """refs #9558 — other andon answers do not run reject cleanup."""
    client, andon = _client_with_open_andon(
        open_prs=[{"number": 7, "headRefName": "feat/issue-100-z"}],
    )
    with (
        patch("issuesmith.andon.project_issue"),
        patch("issuesmith.andon._call_resume_hook"),
        patch("issuesmith.andon._close_rejected") as mock_close,
    ):
        answer(client, andon.id, action, metrics_path=tmp_path / "m.jsonl")
    mock_close.assert_not_called()
    assert client.api_requests == []
    assert client.issue_closes == []


# ---------------------------------------------------------------------------
# andon answer metrics: incident, repeats, via (#10377)
# ---------------------------------------------------------------------------


def _metrics_rows(path) -> list[dict]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    return [json.loads(line) for line in text.splitlines()]


def test_step_andon_incident_from_task_uuid(local_client, tmp_path, monkeypatch):
    """Refs #10377 AC1."""
    from issuesmith.andon import from_comment, raise_step_andon

    task_uuid = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setenv("GHDAG_TASK_UUID", task_uuid)
    number = local_client.issue_create("step incident", "body")
    andon = Andon(
        id=f"issuesmith:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="step failed",
        rule_id="tests.interrupted",
        facts={"failed_step": "p1", "trigger": "step", "rule_ids": ["tests.interrupted"]},
    )
    metrics = tmp_path / "m.jsonl"
    raise_step_andon(local_client, andon, metrics_path=metrics)
    body = _latest_andon_comment_body(local_client, number)
    parsed = from_comment(body)
    assert parsed is not None
    assert parsed.incident == f"task:{task_uuid}"
    raised = next(r for r in _metrics_rows(metrics) if r["event"] == "andon_raised")
    assert raised["incident"] == f"task:{task_uuid}"


def test_step_andon_incident_without_task_uuid(local_client, tmp_path, monkeypatch):
    """Refs #10377 AC1 — fallback incident prefix when no task uuid."""
    from issuesmith.andon import raise_step_andon

    monkeypatch.delenv("GHDAG_TASK_UUID", raising=False)
    number = local_client.issue_create("no uuid", "body")
    andon = Andon(
        id=f"issuesmith:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="step failed",
    )
    metrics = tmp_path / "m.jsonl"
    raise_step_andon(local_client, andon, metrics_path=metrics)
    raised = next(r for r in _metrics_rows(metrics) if r["event"] == "andon_raised")
    assert raised["incident"].startswith(f"andon:{andon.id}@")


def test_andon_raised_records_repeats(local_client, tmp_path):
    """Refs #10377 AC3."""
    from issuesmith.andon import Andon, answer, raise_andon

    number = local_client.issue_create("repeats", "body")
    base = {
        "kind": "blocked",
        "issue": number,
        "step": "p1",
        "rule_id": "tests.interrupted",
        "facts": {"failed_step": "p1", "trigger": "step", "rule_ids": ["tests.interrupted"]},
    }
    metrics = tmp_path / "m.jsonl"
    first = Andon(id=f"wf:{number}:p1:0", summary="first", **base)
    raise_andon(local_client, first, metrics_path=metrics)
    with patch("issuesmith.andon._call_resume_hook"):
        answer(local_client, first.id, "resume_from_p1", metrics_path=metrics)
    second = Andon(id=first.id, summary="second", **base)
    raise_andon(local_client, second, metrics_path=metrics)
    raised = [r for r in _metrics_rows(metrics) if r["event"] == "andon_raised"]
    assert raised[0]["repeats"] == 0
    assert raised[1]["repeats"] == 1


def test_reraise_same_id_writes_superseded_once_each(local_client, tmp_path):
    """Refs #10377 AC6."""
    from issuesmith.andon import raise_andon

    number = local_client.issue_create("superseded", "body")
    andon_id = f"wf:{number}:p1:0"
    metrics = tmp_path / "m.jsonl"
    first = Andon(
        id=andon_id,
        kind="blocked",
        issue=number,
        step="p1",
        summary="first",
        incident="a",
    )
    raise_andon(local_client, first, metrics_path=metrics)
    second = Andon(
        id=andon_id,
        kind="blocked",
        issue=number,
        step="p1",
        summary="second",
    )
    raise_andon(local_client, second, metrics_path=metrics)
    third = Andon(
        id=andon_id,
        kind="blocked",
        issue=number,
        step="p1",
        summary="third",
    )
    raise_andon(local_client, third, metrics_path=metrics)
    closed = [r for r in _metrics_rows(metrics) if r["event"] == "andon_closed"]
    assert len(closed) == 2
    assert closed[0]["reason"] == "superseded"
    assert closed[0]["incident"] == "a"
    raised_rows = [r for r in _metrics_rows(metrics) if r["event"] == "andon_raised"]
    assert closed[1]["incident"] == raised_rows[1]["incident"]


def test_legacy_andon_without_incident_answers(local_client, tmp_path):
    """Refs #10377 AC10."""
    from issuesmith.andon import answer, from_comment, list_open_records, to_comment
    from issuesmith.config import get_config

    number = local_client.issue_create("legacy", "body")
    legacy = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="legacy",
    )
    ns = get_config().label_namespace
    local_client.issue_comment(number, to_comment(legacy))
    local_client.issue_update(number, labels_add=[f"{ns}:andon-blocked"])
    parsed = from_comment(to_comment(legacy))
    assert parsed is not None
    assert parsed.incident == ""
    record = next(r for r in list_open_records(local_client) if r["id"] == legacy.id)
    assert record.get("incident", "") == ""
    metrics = tmp_path / "m.jsonl"
    with patch("issuesmith.andon._call_resume_hook"):
        answer(local_client, legacy.id, "resume", metrics_path=metrics)
    answered = next(r for r in _metrics_rows(metrics) if r["event"] == "andon_answered")
    assert "incident" not in answered


def test_answer_via_auto_answer_and_unknown(local_client, tmp_path):
    """Refs #10377 AC11."""
    from issuesmith.andon import (
        Andon,
        AutoAnswerPlan,
        answer,
        apply_auto_answers,
        raise_andon,
    )
    from issuesmith.config import get_config

    number = local_client.issue_create("via", "body")
    andon_id = f"wf:{number}:p1:0"
    metrics = get_config().paths.metrics
    blocked = Andon(
        id=andon_id,
        kind="blocked",
        issue=number,
        step="p1",
        summary="auto",
        rule_id="tests.interrupted",
        facts={"failed_step": "p1", "rule_ids": ["tests.interrupted"]},
    )
    raise_andon(local_client, blocked, metrics_path=metrics)
    plan = AutoAnswerPlan(
        answers=[
            {
                "andon_id": andon_id,
                "issue": number,
                "rule": "tests.interrupted",
                "action": "resume_from_p1",
            }
        ]
    )
    with patch("issuesmith.andon._call_resume_hook"):
        apply_auto_answers(local_client, plan)
    auto_row = next(r for r in _metrics_rows(metrics) if r.get("via") == "auto_answer")
    assert auto_row["event"] == "andon_answered"

    manual = Andon(
        id=f"wf:{number}:p2:0",
        kind="blocked",
        issue=number,
        step="p2",
        summary="manual",
    )
    raise_andon(local_client, manual, metrics_path=metrics)
    with patch("issuesmith.andon._call_resume_hook"):
        answer(local_client, manual.id, "resume", metrics_path=metrics)
    unknown_row = [r for r in _metrics_rows(metrics) if r["event"] == "andon_answered"][-1]
    assert unknown_row["via"] == "unknown"
