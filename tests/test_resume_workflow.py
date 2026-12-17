"""#3590: resume --from must pass a workflow name to ghdag dag recover."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml
from ghdag.status import StepStatus

from issuesmith.config import reset_config_cache


def _folder_workflow_host(tmp_path: Path, monkeypatch) -> Path:
    """Host with workflows/issuesmith/workflow.yml (YAML name issuesmith, stem workflow)."""
    host = tmp_path / "host"
    host.mkdir()
    workflow_path = host / "workflows" / "issuesmith" / "workflow.yml"
    workflow_path.parent.mkdir(parents=True)
    workflow_path.write_text("name: issuesmith\nhandlers: {}\n", encoding="utf-8")
    exec_path = host / "exec.jsonl"
    exec_path.write_text("", encoding="utf-8")
    cfg_path = host / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "owner/repo",
                "phases": [
                    {
                        "name": "develop",
                        "role": "implementation",
                        "entry_step": "p1",
                        "handler": "impl",
                    },
                ],
                "paths": {
                    "workflow": "workflows/issuesmith/workflow.yml",
                    "exec_jsonl": "exec.jsonl",
                    "queue": "queue.jsonl",
                    "queue_state": "state.json",
                    "queue_lock": "lock",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("ISSUESMITH_QUEUE_DIR", str(host))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.chdir(host)
    reset_config_cache()
    return host


def test_resume_from_step_default_workflow_is_yaml_name(tmp_path, monkeypatch):
    """Refs #9577 AC1."""
    from issuesmith.resume import resume

    _folder_workflow_host(tmp_path, monkeypatch)
    recover = MagicMock(return_value=0)
    with (
        patch("issuesmith.resume._catch_up_base_before_resume", return_value=0),
        patch("issuesmith.resume._generation_keys_available", return_value=True),
        patch("issuesmith.resume._phase_for_handler", return_value=None),
        patch(
            "issuesmith.resume._load_step_statuses",
            return_value=[StepStatus("u-p1", "p1", [], "failed", None, None, None)],
        ),
        patch("issuesmith.resume._run_ghdag_recover", recover),
        patch("issuesmith.resume.handler_for_failed_step", return_value="impl"),
    ):
        assert resume(9564, from_step="p1") == 0
    recover.assert_called_once()
    assert recover.call_args[0][3] == "issuesmith"


def test_catch_up_andon_id_uses_workflow_name(tmp_path, monkeypatch):
    """Refs #9577 AC2."""
    import json
    import subprocess
    from types import SimpleNamespace

    from issuesmith import resume as resume_mod

    host = _folder_workflow_host(tmp_path, monkeypatch)
    issue_num = 9564
    worktree = tmp_path / "wt"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=worktree, check=True)
    exec_path = host / "exec.jsonl"
    rec = {
        "idempotency_key": f"issuesmith:impl:{issue_num}",
        "command": f'bash -lc "worktree_path={worktree} true"',
    }
    exec_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    reset_config_cache()

    client = MagicMock()
    client.issue_get.return_value = {
        "body": "```yaml\nbase_branch: main\n```\n",
        "number": issue_num,
    }
    monkeypatch.setattr(resume_mod, "get_forge", lambda repo=None: client)
    raised: list = []

    def _capture_raise(_client, andon, **_kwargs):
        raised.append(andon)

    with (
        patch(
            "issuesmith.worktree.ensure_base_included",
            return_value=SimpleNamespace(
                status="andon",
                andon=SimpleNamespace(
                    kind="blocked",
                    summary="conflict",
                    rule_id="p0.base_rebase_conflict",
                    options=["handoff"],
                ),
            ),
        ),
        patch("issuesmith.resume.fetch_base_or_raise"),
        patch("issuesmith.andon.raise_andon", side_effect=_capture_raise),
    ):
        rc = resume_mod.resume(issue_num, from_step="p1")
    assert rc == 1
    assert len(raised) == 1
    assert raised[0].id == f"issuesmith:{issue_num}:p1:0"


def test_default_workflow_name_reads_folder_definition_name(tmp_path, monkeypatch):
    """Refs #9239 AC5."""
    from issuesmith.resume import _default_workflow_name

    host = tmp_path / "host"
    host.mkdir()
    workflow_path = host / "workflows" / "develop" / "workflow.yml"
    workflow_path.parent.mkdir(parents=True)
    workflow_path.write_text("name: develop\nhandlers: {}\n", encoding="utf-8")
    cfg_path = host / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "owner/repo",
                "paths": {"workflow": "workflows/develop/workflow.yml"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert _default_workflow_name() == "develop"


def test_cmd_resume_passes_workflow_and_handler():
    from issuesmith.cli import _cmd_resume

    with patch("issuesmith.resume.resume", return_value=0) as mock_resume:
        rc = _cmd_resume(["3541", "--from", "p3", "--workflow", "issuesmith", "--handler", "impl"])
    assert rc == 0
    mock_resume.assert_called_once_with(
        3541, from_step="p3", phase=None, workflow="issuesmith", handler="impl"
    )
