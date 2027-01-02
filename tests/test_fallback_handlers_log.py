from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pytest
import yaml

from issuesmith.contract import ANDON_KINDS
from issuesmith.gate_registry import Violation
from issuesmith.repair import RequiresResult, apply_auto_fixes


@pytest.mark.parametrize("module_name", ["issuesmith.gates.command", "issuesmith.gates.worktree"])
def test_baseline_ref_logs_on_failure(module_name, monkeypatch, caplog):
    mod = importlib.import_module(module_name)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))
    with caplog.at_level(logging.WARNING):
        assert mod._baseline_ref(Path("/w"), "main") == "origin/main"
    w = [r for r in caplog.records if r.name == module_name and r.levelno == logging.WARNING]
    assert len(w) == 1 and "git merge-base" in w[0].getMessage()
def test_reconcile_list_issues_logs(tmp_path, monkeypatch, pytestconfig, caplog):
    from issuesmith.config import reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    queue_dir = tmp_path / "queue"
    data = yaml.safe_load(bundled.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
    }
    cfg_copy = tmp_path / "issuesmith.yaml"
    cfg_copy.write_text(yaml.safe_dump(data))
    monkeypatch.delenv("ISSUESMITH_QUEUE_DIR", raising=False)
    monkeypatch.delenv("METRICS_JSONL_PATH", raising=False)
    monkeypatch.delenv("AGENT_SKILLS_DIR", raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_copy))
    reset_config_cache()

    from issuesmith.ops.labels import reconcile

    class C:
        list_issues = staticmethod(lambda **_k: (_ for _ in ()).throw(RuntimeError()))
        api_request = staticmethod(lambda *_a, **_k: [])
        get_issue_comments = staticmethod(lambda *_a, **_k: [])

    with caplog.at_level(logging.WARNING):
        assert reconcile(C()) == []
    w = [r for r in caplog.records if r.name == "issuesmith.ops.labels" and r.levelno == logging.WARNING and "reconcile:" in r.getMessage()]
    assert len(w) == len(ANDON_KINDS)

def _reconcile_env(tmp_path, monkeypatch, pytestconfig):
    from issuesmith.config import reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    queue_dir = tmp_path / "queue"
    data = yaml.safe_load(bundled.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
    }
    cfg_copy = tmp_path / "issuesmith.yaml"
    cfg_copy.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH", "AGENT_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_copy))
    reset_config_cache()


def test_reconcile_fix_skips_issue_with_unreadable_comments(
    tmp_path, monkeypatch, pytestconfig, caplog
):
    _reconcile_env(tmp_path, monkeypatch, pytestconfig)
    from issuesmith.config import get_config
    from issuesmith.ops.labels import reconcile

    ns = get_config().label_namespace
    andon_label = f"{ns}:andon-{ANDON_KINDS[0]}"

    class C:
        def __init__(self):
            self.updates = []

        def list_issues(self, label=None, state=None):
            if label == andon_label:
                return [{"number": 1}, {"number": 2}]
            return []

        def api_request(self, *_a, **_k):
            return [
                {"number": 1, "labels": [{"name": andon_label}]},
                {"number": 2, "labels": [{"name": andon_label}]},
            ]

        def get_issue_comments(self, num):
            if num == 1:
                raise RuntimeError("boom")
            return []

        def issue_update(self, num, **kw):
            self.updates.append((num, kw))

    c = C()
    with caplog.at_level(logging.WARNING):
        result = reconcile(c, fix=True)
    assert [d["issue"] for d in result] == [2]
    assert [u[0] for u in c.updates] == [2]
    assert any("#1" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_reconcile_fix_keeps_label_whose_listing_failed(
    tmp_path, monkeypatch, pytestconfig
):
    _reconcile_env(tmp_path, monkeypatch, pytestconfig)
    from issuesmith.config import get_config
    from issuesmith.ops.labels import reconcile

    ns = get_config().label_namespace
    andon_label = f"{ns}:andon-{ANDON_KINDS[0]}"

    class C:
        def __init__(self):
            self.updates = []

        def list_issues(self, label=None, state=None):
            raise RuntimeError("down")

        def api_request(self, *_a, **_k):
            return [{"number": 1, "labels": [{"name": andon_label}]}]

        def get_issue_comments(self, num):
            return []

        def issue_update(self, num, **kw):
            self.updates.append((num, kw))

    c = C()
    assert reconcile(c, fix=True) == []
    assert c.updates == []


def test_apply_auto_fixes_logs(caplog):
    class G:
        fix = staticmethod(lambda _i: (_ for _ in ()).throw(RuntimeError()))

    v = Violation("mygate.rule", "fail", "m", None, True, None)
    with caplog.at_level(logging.WARNING):
        out, _ = apply_auto_fixes(RequiresResult(blocking=[v]), {"mygate": G()}, None)
    w = [r for r in caplog.records if r.name == "issuesmith.repair" and r.levelno == logging.WARNING]
    assert out.blocking == [v] and not out.auto_fixed and len(w) == 1 and "mygate" in w[0].getMessage()



def test_reconcile_fix_keeps_andon_label_when_answer_is_by_a_reader(
    tmp_path, monkeypatch, pytestconfig
):
    _reconcile_env(tmp_path, monkeypatch, pytestconfig)
    from issuesmith.andon import AndonRecord, _answer_comment, to_comment
    from issuesmith.config import get_config
    from issuesmith.ops.labels import reconcile

    ns = get_config().label_namespace
    kind = ANDON_KINDS[0]
    andon = AndonRecord(
        id=f"{ns}:1:review:0", kind=kind, issue=1, step="review", rule_id="r.x", summary="s"
    )
    comments = [
        {"id": 1, "author": "bot", "body": to_comment(andon)},
        {"id": 2, "author": "reader", "body": _answer_comment(andon.id, "resume", "human")},
    ]

    class C:
        repo = "o/r"

        def __init__(self):
            self.updates = []

        def graphql(self, query, variables=None):
            return {"viewer": {"login": "bot"}}

        def list_issues(self, label=None, state=None):
            return [{"number": 1}] if label == f"{ns}:andon-{kind}" else []

        def api_request(self, path, **_k):
            if "collaborators" in path:
                return {"permission": "read"}
            return [{"number": 1, "labels": [{"name": f"{ns}:andon-{kind}"}]}]

        def get_issue_comments(self, num):
            return comments

        def issue_update(self, num, **kw):
            self.updates.append((num, kw))

    c = C()
    assert reconcile(c, fix=True) == []
    assert c.updates == []
