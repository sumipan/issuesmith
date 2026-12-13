"""Develop line diagnose step (issue #8078)."""

from __future__ import annotations

import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from issuesmith.andon import Andon, list_open_records, raise_andon
from issuesmith.config import StepConfig, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.engine import RetryReason, RetrySignal
from issuesmith.lines.develop import diagnose as develop_diagnose
from issuesmith.ops import dispatch as dispatch_mod


def _write_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    template_body: str,
    on_proposal: str | None = None,
) -> Path:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    quota_path = jobs / "quota-gate.json"
    quota_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "deferred_tasks": {},
                "draining_engines": {},
                "running_tasks": {},
                "engines": {
                    "shell": {
                        "status": "available",
                        "observed_at": "2026-11-26T00:00:00+00:00",
                        "reason": "t",
                        "resume_at": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    done = jobs / "done"
    done.mkdir()
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "diagnose.md").write_text(template_body, encoding="utf-8")
    (tmp_path / "workflows" / "issuesmith.yml").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "workflows" / "issuesmith.yml").write_text(
        "name: issuesmith\ntemplate_dir: templates\n",
        encoding="utf-8",
    )
    engine_state = tmp_path / ".pipeline-state" / "issuesmith-engine.yml"
    engine_state.parent.mkdir(parents=True, exist_ok=True)
    engine_state.write_text(
        yaml.safe_dump({"design": {"engine": "shell", "model": "bash"}}),
        encoding="utf-8",
    )
    shell_bin = tmp_path / "bin"
    shell_bin.mkdir()
    data = {
        "repo": "example/repo",
        "supported_repos": ["sumipan/issuesmith"],
        "andon": {"diagnose": {"role": "design", "on_proposal": on_proposal}},
        "paths": {
            "exec_jsonl": str(jobs / "exec.jsonl"),
            "done_dir": str(done),
            "template_dir": str(templates),
            "workflow": str(tmp_path / "workflows" / "issuesmith.yml"),
            "quota_state": str(quota_path),
            "queue_lock": str(jobs / "queue.lock"),
            "metrics": str(jobs / "metrics.jsonl"),
            "engine_state": str(engine_state),
        },
        "engines": {"design": {"heavy": [["shell", "bash"]], "timeout_sec": 10}},
        "steps": {
            "p1": {"module": "x"},
            "implement": {"module": "x"},
            "diagnose": {
                "module": "issuesmith.lines.develop.diagnose",
                "template": "diagnose.md",
            },
        },
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    monkeypatch.chdir(tmp_path)
    reset_config_cache()
    from ghdag.llm import Permission

    import issuesmith.engine as engine_mod

    shell_perm = Permission(
        permission_mode="bypassPermissions",
        output_format="text",
        stream=False,
    )
    monkeypatch.setitem(engine_mod._PERMISSION_OVERRIDES, "shell", shell_perm)
    monkeypatch.setattr(engine_mod, "_maybe_raise_guarded_transient", lambda *_a, **_k: None)
    monkeypatch.setattr(engine_mod, "QUOTA_STATE_PATH", quota_path)
    monkeypatch.setattr(
        engine_mod,
        "_GUARDED_TRANSIENT_STATE_FILE",
        quota_path.parent / "engine-transient-retries.json",
    )
    monkeypatch.setattr(engine_mod, "METRICS_FILE", jobs / "metrics.jsonl")
    monkeypatch.setenv("METRICS_JSONL_PATH", str(jobs / "metrics.jsonl"))
    monkeypatch.setitem(engine_mod.HEAVY_ROUTES, "design", (("shell", "bash"),))
    monkeypatch.setitem(engine_mod.ROLE_ENGINES, "design", ("shell",))

    def _fake_execute(
        role: str,
        order: str,
        *,
        cwd: str | None = None,
        template: str | None = None,
        tier: str | None = None,
        engine: str | None = None,
        isolation: bool | None = None,
        **_kwargs: object,
    ) -> engine_mod._EngineProcess:
        proc = subprocess.run(
            ["bash", "-c", order],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        output = proc.stdout
        input_match = re.search(r'INPUT="([^"]+)"', order)
        if input_match:
            sidecar = Path(input_match.group(1) + ".out")
            if sidecar.is_file():
                output = sidecar.read_text(encoding="utf-8")
        return engine_mod._EngineProcess(
            args=["bash", "-c", order],
            returncode=proc.returncode,
            stdout=output,
            stderr=proc.stderr or "",
            failure_class=None,
            engine_used="shell",
        )

    monkeypatch.setattr(engine_mod, "_execute", _fake_execute)
    return cfg_path


def _engine_state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "jobs" / "diagnose"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _shell_template(mode_file: str = "diagnose-engine-mode.txt") -> str:
    return textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        INPUT="${{diagnosis_input}}"
        STATE_DIR="$$(dirname "$$INPUT")"
        OUTPUT="$$INPUT.out"
        MODE_FILE="$$STATE_DIR/{mode_file}"
        MODE="edit_issue"
        if [[ -f "$$MODE_FILE" ]]; then MODE="$$(cat "$$MODE_FILE")"; fi
        COUNT_FILE="$$STATE_DIR/diagnose-engine-count.txt"
        n=0
        if [[ -f "$$COUNT_FILE" ]]; then n="$$(cat "$$COUNT_FILE")"; fi
        echo $$((n + 1)) >"$$COUNT_FILE"
        case "$$MODE" in
          edit_issue)
            cat <<'EOF' >"$$OUTPUT"
```andon-diagnosis
fix_kind: edit_issue
summary: widen paths
allow_paths_add:
  - src/foo.py
```
```ghdag
status: ok
code: DIAGNOSIS_DONE
```
EOF
            ;;
          fix_line)
            cat <<'EOF' >"$$OUTPUT"
```andon-diagnosis
fix_kind: fix_line
summary: root fix
target_repo: sumipan/issuesmith
title: fix root cause
body: design fix
```
```ghdag
status: ok
code: DIAGNOSIS_DONE
```
EOF
            ;;
          bad_kind)
            cat <<'EOF' >"$$OUTPUT"
```andon-diagnosis
fix_kind: clean_env
summary: nope
steps:
  - wipe
rerun_from: p1
```
```ghdag
status: ok
code: DIAGNOSIS_DONE
```
EOF
            ;;
          engine_fail)
            printf '%s\\n' '```ghdag' 'status: failed' 'code: DIAGNOSIS' '```'
            exit 1
            ;;
          done_exit_1)
            cat <<'EOF' >"$$OUTPUT"
```andon-diagnosis
fix_kind: edit_issue
summary: must not persist
allow_paths_add:
  - src/foo.py
```
```ghdag
status: ok
code: DIAGNOSIS_DONE
```
EOF
            exit 1
            ;;
          reply_block_done)
            cat <<'EOF' >"$$OUTPUT"
```andon-diagnosis
fix_kind: edit_issue
summary: widen paths
allow_paths_add:
  - src/foo.py
```
```ghdag
status: ok
code: DIAGNOSIS_DONE
```
EOF
            ;;
        esac
        """
    )


def _ctx(tmp_path: Path, issue_number: int) -> StepContext:
    return StepContext(
        issue_number=str(issue_number),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        target_repo="example/repo",
        issue_repo="example/repo",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(tmp_path / "worktree"),
        branch="feat/x",
    )


def _raise_blocked(client, number: int, metrics: Path) -> Andon:
    andon = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="blocked",
        facts={"failed_step": "p1", "trigger": "step", "rule_ids": ["ac_format.missing"]},
        options=[],
    )
    raise_andon(client, andon, metrics_path=metrics)
    return andon


def _diagnose_dispatch_args(tmp_path: Path, issue_number: int) -> list[str]:
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    return [
        "diagnose",
        f"issue_number={issue_number}",
        "workflow_name=issuesmith",
        f"worktree_path={worktree}",
        "base_branch=main",
        "handler_name=develop",
        "is_cross_repo=false",
    ]


def _andon_awaiting_diagnosis(client, number: int, metrics: Path):
    andon = _raise_blocked(client, number, metrics)
    from issuesmith.andon import note

    note(client, andon.id, "diagnosis_requested", andon.id)
    return andon


@pytest.fixture
def forge_client(tmp_path, monkeypatch):
    from ghdag.forge import get_forge

    _write_config(tmp_path, monkeypatch, template_body=_shell_template())
    client = get_forge()
    yield client
    reset_config_cache()


def test_failed_diagnosis_keeps_original_andon_open(tmp_path, forge_client, monkeypatch):
    """Refs #9647 AC1."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "engine_fail", encoding="utf-8"
    )
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    records = list_open_records(forge_client)
    assert len(records) == 1
    assert records[0]["id"] == andon.id
    assert records[0]["notes"]["diagnosis"] == "failed"


def test_reply_block_done_attaches_proposal(tmp_path, forge_client):
    """Refs #9803 AC1."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "reply_block_done", encoding="utf-8"
    )
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    records = list_open_records(forge_client)
    assert len(records) == 1
    assert records[0]["id"] == andon.id
    assert records[0]["notes"]["diagnosis"] == "edit_issue"


def test_output_without_done_signal_is_failure(tmp_path, forge_client, monkeypatch):
    """Refs #9803 AC3."""
    import issuesmith.engine as engine_mod

    proposal_only = textwrap.dedent(
        """\
        ```andon-diagnosis
        fix_kind: edit_issue
        summary: widen paths
        allow_paths_add:
          - src/foo.py
        ```
        """
    )
    calls: list[str] = []

    def _same_output(
        role: str, order: str, **_kwargs: object
    ) -> engine_mod._EngineProcess:
        calls.append(order)
        return engine_mod._EngineProcess(
            args=["fake"],
            returncode=0,
            stdout=proposal_only,
            stderr="",
            failure_class=None,
            engine_used="shell",
        )

    monkeypatch.setattr(engine_mod, "_execute", _same_output)
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    records = list_open_records(forge_client)
    assert len(records) == 1
    assert records[0]["id"] == andon.id
    assert records[0]["notes"]["diagnosis"] == "failed"
    assert len(calls) == 2


def test_successful_diagnosis_attaches_proposal_to_open_andon(tmp_path, forge_client):
    """Refs #9647 AC3."""
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    records = list_open_records(forge_client)
    assert len(records) == 1
    assert records[0]["id"] == andon.id
    assert records[0]["notes"]["diagnosis"] == "edit_issue"


def test_successful_diagnosis_records_issue_state(tmp_path, forge_client):
    """Refs #9908 AC5."""
    from issuesmith.config import get_config
    from issuesmith.diagnose import diagnoses_ledger_path

    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("blocked", "```yaml\nbase_branch: main\n```")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    ledger = diagnoses_ledger_path(get_config().root)
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    row = next(r for r in rows if r.get("andon_id") == andon.id)
    state = row.get("state")
    assert isinstance(state, dict)
    assert set(state) == {"step", "body", "pr_head", "base_head"}


def test_paused_engine_defers_diagnosis_and_keeps_andon_open(
    tmp_path, forge_client, monkeypatch, capsys
):
    """Refs #9647 AC4."""
    calls = {"n": 0}
    shell_guarded = develop_diagnose.run_guarded_output

    def guarded(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None, role="design")
        return shell_guarded(*args, **kwargs)

    monkeypatch.setattr(develop_diagnose, "run_guarded_output", guarded)
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _andon_awaiting_diagnosis(forge_client, number, metrics)
    rc = dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    assert rc == 0
    assert "status: wait_quota" in capsys.readouterr().out
    records = list_open_records(forge_client)
    assert len(records) == 1
    assert records[0]["id"] == andon.id
    assert "diagnosis" not in records[0]["notes"]
    dispatch_mod.main(_diagnose_dispatch_args(tmp_path, number))
    records = list_open_records(forge_client)
    assert records[0]["notes"]["diagnosis"] == "edit_issue"


def test_diagnose_builds_input_from_andon_and_artifacts(tmp_path, forge_client, monkeypatch):
    """Refs #8078 AC1."""
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "issue body")
    andon = _raise_blocked(forge_client, number, metrics)
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    wt = tmp_path / "worktree"
    wt.mkdir()
    result = develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert result.status == "done"
    digest_path = tmp_path / "jobs" / "diagnose"
    files = list(digest_path.glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["andon"]["facts"]["failed_step"] == "p1"
    assert payload["paths"]["worktree"] == str(wt.resolve())
    assert "edit_issue" in payload["allowed_fix_kinds"]
    count = int((tmp_path / "jobs" / "diagnose" / "diagnose-engine-count.txt").read_text())
    assert count == 1
    records = list_open_records(forge_client)
    assert records[0]["notes"]["diagnosis"] == "edit_issue"


def test_resolves_result_and_stderr_from_exec_and_audit(tmp_path, monkeypatch):
    """Refs #8078 AC2."""
    template = _shell_template()
    _write_config(tmp_path, monkeypatch, template_body=template)
    from ghdag.forge import get_forge

    client = get_forge()
    metrics = tmp_path / "m.jsonl"
    number = client.issue_create("body", "body")
    andon = _raise_blocked(client, number, metrics)
    from issuesmith.andon import note

    note(client, andon.id, "diagnosis_requested", andon.id)
    jobs = tmp_path / "jobs"
    result_file = jobs / "p1-result.md"
    result_file.write_text("failed", encoding="utf-8")
    stderr_file = jobs / "p1.err"
    stderr_file.write_text("boom", encoding="utf-8")
    task_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    exec_row = {
        "uuid": task_uuid,
        "result_path": str(result_file),
        "idempotency_key": f"issuesmith:p1:{number}:2",
        "annotations": {"step_name": "p1"},
    }
    (jobs / "exec.jsonl").write_text(json.dumps(exec_row) + "\n", encoding="utf-8")
    audit_row = {"uuid": task_uuid, "stderr_path": str(stderr_file)}
    (jobs / "audit.jsonl").write_text(json.dumps(audit_row) + "\n", encoding="utf-8")

    record = next(r for r in list_open_records(client) if r["id"] == andon.id)
    record = dict(record)
    record["evidence"] = f"uuid={task_uuid}"

    input_payload = develop_diagnose._build_input(
        client,
        record,
        issue=number,
        worktree=None,
        exec_jsonl=jobs / "exec.jsonl",
    )
    assert input_payload["paths"]["result_path"] == str(result_file.resolve())
    assert input_payload["paths"]["stderr_path"] == str(stderr_file.resolve())
    reset_config_cache()


def test_edit_issue_proposal_leaves_issue_body_unchanged(tmp_path, forge_client):
    """Refs #8078 AC3."""
    metrics = tmp_path / "m.jsonl"
    body_before = "line one\n"
    number = forge_client.issue_create("body", body_before)
    andon = _raise_blocked(forge_client, number, metrics)
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    body_after = forge_client.issue_get(number, fields=["body"])["body"]
    assert body_after == body_before
    ledger = (tmp_path / "jobs" / "issuesmith-diagnoses.jsonl").read_text(encoding="utf-8")
    assert "edit_issue" in ledger


def test_fix_line_adds_signature_without_new_issue(tmp_path, forge_client, monkeypatch):
    """Refs #8078 AC4."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "fix_line", encoding="utf-8"
    )
    metrics = tmp_path / "m.jsonl"
    open_count = len(forge_client.list_all_issues("open"))
    number = forge_client.issue_create("body", "body")
    andon = Andon(
        id=f"wf:{number}:p1:0",
        kind="blocked",
        issue=number,
        step="p1",
        summary="blocked",
        facts={"failed_step": "p1", "trigger": "gate_error", "rule_ids": []},
        options=[],
    )
    raise_andon(forge_client, andon, metrics_path=metrics)
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert len(forge_client.list_all_issues("open")) == open_count + 1
    comments = forge_client.get_issue_comments(number)
    joined = "\n".join(c["body"] for c in comments)
    assert "<!-- issuesmith-diagnosis:" in joined


def test_rejects_disallowed_fix_kind(tmp_path, forge_client, monkeypatch):
    """Refs #8078 AC5."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "bad_kind", encoding="utf-8"
    )
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _raise_blocked(forge_client, number, metrics)
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    records = list_open_records(forge_client)
    assert records[0]["notes"]["diagnosis"] == "failed"


def test_skips_second_llm_run_after_failure(tmp_path, forge_client, monkeypatch):
    """Refs #8078 AC6."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "bad_kind", encoding="utf-8"
    )
    metrics = tmp_path / "m.jsonl"
    number = forge_client.issue_create("body", "body")
    andon = _raise_blocked(forge_client, number, metrics)
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    step = StepConfig(template="diagnose.md")
    develop_diagnose.run(_ctx(tmp_path, number), step)
    develop_diagnose.run(_ctx(tmp_path, number), step)
    count = int((tmp_path / "jobs" / "diagnose" / "diagnose-engine-count.txt").read_text())
    assert count == 1


def test_nonzero_engine_exit_with_done_marker_is_failure(tmp_path, forge_client):
    """A guarded engine failure cannot be promoted by a stale success marker."""
    _engine_state_dir(tmp_path).joinpath("diagnose-engine-mode.txt").write_text(
        "done_exit_1", encoding="utf-8"
    )
    number = forge_client.issue_create("body", "body")
    andon = _raise_blocked(forge_client, number, tmp_path / "m.jsonl")
    from issuesmith.andon import note

    note(forge_client, andon.id, "diagnosis_requested", andon.id)
    result = develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert result.status == "done"
    record = next(r for r in list_open_records(forge_client) if r["id"] == andon.id)
    assert record["notes"]["diagnosis"] == "failed"


def test_on_proposal_hook_records_payload(tmp_path, monkeypatch):
    """Refs #8078 AC13."""
    import sys

    out_path = tmp_path / "hook-out.txt"
    hook_mod = tmp_path / "hook_mod.py"
    hook_mod.write_text(
        f"OUT = {out_path.as_posix()!r}\n"
        "def capture(payload):\n"
        "    open(OUT, 'w', encoding='utf-8').write(payload['fix_kind'])\n",
        encoding="utf-8",
    )
    sys.path.insert(0, str(tmp_path))
    template = _shell_template()
    _write_config(
        tmp_path,
        monkeypatch,
        template_body=template,
        on_proposal="hook_mod:capture",
    )
    from ghdag.forge import get_forge

    client = get_forge()
    metrics = tmp_path / "m.jsonl"
    number = client.issue_create("body", "body")
    andon = _raise_blocked(client, number, metrics)
    from issuesmith.andon import note

    note(client, andon.id, "diagnosis_requested", andon.id)
    develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert out_path.read_text(encoding="utf-8") == "edit_issue"
    reset_config_cache()
    sys.path.remove(str(tmp_path))


def test_on_proposal_hook_error_still_persists_proposal(tmp_path, monkeypatch):
    """Refs #8078 AC14."""
    hook_mod = tmp_path / "hook_mod.py"
    hook_mod.write_text("def boom(_payload): raise RuntimeError('nope')\n", encoding="utf-8")
    import sys

    sys.path.insert(0, str(tmp_path))
    template = _shell_template()
    _write_config(
        tmp_path,
        monkeypatch,
        template_body=template,
        on_proposal="hook_mod:boom",
    )
    from ghdag.forge import get_forge

    client = get_forge()
    metrics = tmp_path / "m.jsonl"
    number = client.issue_create("body", "body")
    andon = _raise_blocked(client, number, metrics)
    from issuesmith.andon import note

    note(client, andon.id, "diagnosis_requested", andon.id)
    result = develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert result.status == "done"
    records = list_open_records(client)
    assert records[0]["notes"]["diagnosis"] == "edit_issue"
    reset_config_cache()
    sys.path.remove(str(tmp_path))


def test_diagnose_runs_llm_read_only(tmp_path, monkeypatch) -> None:
    """Refs #8402 AC8."""
    captured: list[dict[str, str] | None] = []

    def _shell_guarded(
        role: str,
        template_path: str,
        variables: list[str],
        success_statuses: list[str],
        failure_status: str,
        cwd: str | None = None,
        *,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        captured.append(extra_env)
        return (
            0,
            "```ghdag\nstatus: ok\ncode: DIAGNOSIS_DONE\n```\n",
        )

    template = _shell_template()
    _write_config(tmp_path, monkeypatch, template_body=template)
    monkeypatch.setattr(develop_diagnose, "run_guarded_output", _shell_guarded)
    from ghdag.forge import get_forge

    client = get_forge()
    metrics = tmp_path / "m.jsonl"
    number = client.issue_create("body", "body")
    andon = _raise_blocked(client, number, metrics)
    from issuesmith.andon import note

    note(client, andon.id, "diagnosis_requested", andon.id)
    develop_diagnose.run(_ctx(tmp_path, number), StepConfig(template="diagnose.md"))
    assert captured == [{"ISSUESMITH_READ_ONLY": "1"}]
    reset_config_cache()
