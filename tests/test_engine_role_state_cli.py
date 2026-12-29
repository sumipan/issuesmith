"""Role switching, state validation, check, clear and reply blocks of ``engine``."""

from __future__ import annotations

import dataclasses
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from ghdag.llm import ENGINE_SPECS
from ghdag.quota import QuotaGate

from issuesmith import engine
from issuesmith.config import get_config, reset_config_cache

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
COMMANDS = {name: ENGINE_SPECS[name].cli for name in ("claude", "codex", "cursor")}
ALL_ENGINES = tuple(COMMANDS)


@pytest.fixture
def root(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    # Every role may use two engines, so a switch to a second engine is possible.
    for role_cfg in data["engines"].values():
        first = role_cfg["heavy"][0][0]
        other = next(e for e in ("claude", "codex") if e != first)
        role_cfg["heavy"].append([other, "alt-model"])
    queue_dir = tmp_path / "queue"
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(queue_dir / "issuesmith-queue.jsonl"),
        "queue_state": str(queue_dir / "issuesmith-queue-state.json"),
        "queue_lock": str(queue_dir / "issuesmith-queue.lock"),
        "metrics": str(tmp_path / "metrics.jsonl"),
        "quota_state": str(tmp_path / "quota-gate.json"),
        "engine_state": str(tmp_path / "state" / "engine.yml"),
        "workflow": str(tmp_path / "workflow.yml"),
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH", "AGENT_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    # Workflow that matches the module-declared steps, so check has no drift.
    steps = [
        {"id": sid, "engine": "shell", "model": "bash"}
        for sid, step in get_config().steps.items()
        if step.module
    ]
    (tmp_path / "workflow.yml").write_text(
        yaml.safe_dump({"handlers": {"main": {"steps": steps}}})
    )
    yield tmp_path
    reset_config_cache()


@pytest.fixture
def bin_dir(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = root / "bin"
    path.mkdir()
    for cmd in COMMANDS.values():
        stub = path / cmd
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(path))
    return path


def _write_models(root: Path, models: dict[str, list[str]]) -> None:
    (root / ".ghdag").mkdir(exist_ok=True)
    (root / ".ghdag" / "models.yml").write_text(yaml.safe_dump({"engines": models}))


def _role_and_other_engine() -> tuple[str, str, str]:
    """A role, its current engine and another engine the role allows."""
    for role, allowed in engine.ROLE_ENGINES.items():
        current = engine.resolve(role).engine
        others = [e for e in allowed if e != current]
        if others:
            return role, current, others[0]
    raise AssertionError("no role with two engines")


def _show(capsys: pytest.CaptureFixture[str]) -> dict[str, dict[str, str]]:
    assert engine.main(["show", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    return {item["role"]: item for item in out["roles"]}


def test_switch_to_engine_role_cannot_use_lists_allowed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    assert engine.main(["switch", role, "no-such-engine"]) != 0
    err = capsys.readouterr().err
    assert "error[" in err
    for allowed in engine.ROLE_ENGINES[role]:
        assert allowed in err
    assert not (root / "state" / "engine.yml").exists()


def test_switch_persists_and_show_reports_new_engine(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role, _, target = _role_and_other_engine()
    assert engine.main(["switch", role, target, "--model", "custom-model"]) == 0
    capsys.readouterr()
    assert (root / "state" / "engine.yml").is_file()
    shown = _show(capsys)[role]
    assert shown["engine"] == target
    assert shown["model"] == "custom-model"


def test_switch_without_model_uses_heavy_model_of_engine(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role, _, target = _role_and_other_engine()
    assert engine.main(["switch", role, target]) == 0
    capsys.readouterr()
    expected = next(m for e, m in engine.HEAVY_ROUTES[role] if e == target)
    assert _show(capsys)[role]["model"] == expected


def test_switch_keeps_light_model_only_when_engine_unchanged(root: Path) -> None:
    role, current, other = _role_and_other_engine()
    assert engine.main(["switch", role, current, "--light-model", "lite"]) == 0
    assert engine.main(["switch", role, current]) == 0
    assert engine.load_state()[role]["light_model"] == "lite"
    assert engine.main(["switch", role, other]) == 0
    assert "light_model" not in engine.load_state()[role]


def test_check_reports_missing_engine_command(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    command = COMMANDS[engine.resolve(role).engine]
    (bin_dir / command).unlink()
    assert engine.main(["check", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any(role in e and command in e for e in payload["errors"])


def test_check_passes_when_commands_exist(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Keep the cursor listing probe out of the way: use non-cursor engines.
    for r in engine.ROLE_ENGINES:
        if engine.resolve(r).engine == "cursor":
            target = next(e for e in engine.ROLE_ENGINES[r] if e != "cursor")
            assert engine.main(["switch", r, target]) == 0
    capsys.readouterr()
    assert engine.main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "errors": []}


def test_check_reports_workflow_drift(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "workflow.yml").write_text(yaml.safe_dump({"handlers": {}}))
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("missing from workflow" in e for e in errors)


def test_check_rejects_light_model_outside_allowlist(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role, current, _ = _role_and_other_engine()
    _write_models(root, {e: ["listed-model"] for e in ALL_ENGINES})
    assert engine.main(["switch", role, current, "--light-model", "unlisted"]) == 0
    capsys.readouterr()
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any(
        role in e and "light_model (state)" in e and f"{current}: unlisted" in e
        for e in errors
    )


def test_check_accepts_light_model_in_allowlist(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role, current, _ = _role_and_other_engine()
    _write_models(root, {e: ["listed-model"] for e in ALL_ENGINES})
    assert engine.main(["switch", role, current, "--light-model", "listed-model"]) == 0
    capsys.readouterr()
    assert engine.main(["check", "--json"]) in (0, 1)
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert not any("light_model" in e for e in errors)


def test_check_reports_unavailable_cursor_model(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (bin_dir / COMMANDS["cursor"]).write_text("#!/bin/sh\necho 'listed-model - Listed'\n")
    assert engine.resolve("implementation").engine == "cursor"
    assert engine.main(["switch", "implementation", "cursor", "--model", "gone"]) == 0
    capsys.readouterr()
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("unavailable Cursor model: gone" in e for e in errors)


def test_check_reports_failing_cursor_model_listing(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (bin_dir / COMMANDS["cursor"]).write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("implementation:" in e and "boom" in e for e in errors)


def _use_heavy_routes(
    root: Path, routes: list[list[str]], *, roles: tuple[str, ...] | None = None
) -> None:
    """Rewrite the config so the roles use the given heavy routes and no light route."""
    cfg_path = root / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    for name, role_cfg in data["engines"].items():
        if roles is not None and name not in roles:
            continue
        role_cfg["heavy"] = [list(pair) for pair in routes]
        role_cfg.pop("light", None)
    cfg_path.write_text(yaml.safe_dump(data))
    reset_config_cache()


def _register_custom(monkeypatch: pytest.MonkeyPatch) -> str:
    spec = dataclasses.replace(ENGINE_SPECS["claude"], name="custom", cli="custom-cli")
    monkeypatch.setitem(ENGINE_SPECS, "custom", spec)
    return spec.cli


def _stub(bin_dir: Path, command: str) -> None:
    path = bin_dir / command
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)


def test_check_accepts_registered_engine_with_command(
    root: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub(bin_dir, _register_custom(monkeypatch))
    _use_heavy_routes(root, [["custom", "custom-model"]])
    assert engine.main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "errors": []}


def test_check_reports_missing_command_of_registered_engine(
    root: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _register_custom(monkeypatch)
    _use_heavy_routes(root, [["custom", "custom-model"]])
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    role = next(iter(engine.ROLE_ENGINES))
    assert any(role in e and "custom-cli" in e for e in errors)


def test_check_reports_unregistered_engine(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_heavy_routes(root, [["custom", "custom-model"]])
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    role = next(iter(engine.ROLE_ENGINES))
    assert any(role in e and "not registered" in e and "custom" in e for e in errors)


def test_check_reports_missing_fallback_command(
    root: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = _register_custom(monkeypatch)
    _stub(bin_dir, command)
    _use_heavy_routes(root, [["claude", "m1"], ["custom", "custom-model"]])
    (bin_dir / command).unlink()
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    role = next(iter(engine.ROLE_ENGINES))
    assert any(role in e and command in e for e in errors)


def test_check_rejects_heavy_model_outside_allowlist(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_heavy_routes(root, [["claude", "unlisted-heavy"]])
    _write_models(root, {e: ["listed-model"] for e in ALL_ENGINES})
    assert engine.main(["check", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    role = next(iter(engine.ROLE_ENGINES))
    assert any(
        role in e and "heavy" in e and "claude" in e and "unlisted-heavy" in e
        for e in errors
    )


def test_check_plain_output_marks_rejections(
    root: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "workflow.yml").write_text(yaml.safe_dump({"handlers": {}}))
    assert engine.main(["check"]) == 1
    assert "REJECTED:" in capsys.readouterr().out


def test_show_plain_lists_each_role(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert engine.main(["show"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("state_source\t")
    for role in engine.ROLE_ENGINES:
        selection = engine.resolve(role)
        assert f"{role}\t{selection.engine}\t{selection.model}" in lines


def test_resolve_prints_selected_field(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    assert engine.main(["resolve", role, "--field", "engine"]) == 0
    assert capsys.readouterr().out.strip() == engine.resolve(role).engine
    assert engine.main(["resolve", role]) == 0
    selection = engine.resolve(role)
    assert capsys.readouterr().out.strip() == f"{selection.engine}\t{selection.model}"


def test_resolve_light_tier_reports_allowlist_violation(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role, current, _ = _role_and_other_engine()
    _write_models(root, {e: ["listed-model"] for e in ALL_ENGINES})
    assert engine.main(["switch", role, current, "--light-model", "unlisted"]) == 0
    capsys.readouterr()
    assert engine.main(["resolve", role, "--tier", "light"]) == 0
    out = capsys.readouterr().out
    assert "allowlist_valid: false" in out
    assert "unlisted" in out


def _write_state(root: Path, content: object) -> None:
    path = root / "state" / "engine.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(content if isinstance(content, str) else yaml.safe_dump(content))


def _error_for_state(
    root: Path, content: object, capsys: pytest.CaptureFixture[str]
) -> str:
    _write_state(root, content)
    assert engine.main(["show"]) != 0
    err = capsys.readouterr().err
    assert "error[CONFIG_ERROR]" in err
    return err


def test_state_that_is_not_a_mapping_is_rejected(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "must be a mapping" in _error_for_state(root, "- a\n- b\n", capsys)


def test_state_with_bad_engine_names_role_and_allowed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    err = _error_for_state(root, {role: {"engine": "bogus", "model": "m"}}, capsys)
    assert f"{role} engine must be one of" in err


@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ({"model": ""}, "model must be a non-empty string"),
        ({"timeout_sec": -1}, "timeout_sec must be a positive number"),
        ({"light_model": ""}, "light_model must be a non-empty string"),
    ],
)
def test_state_with_bad_field_names_role_and_field(
    root: Path, capsys: pytest.CaptureFixture[str], extra: dict, fragment: str
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    entry = {"engine": engine.resolve(role).engine, "model": "m", **extra}
    err = _error_for_state(root, {role: entry}, capsys)
    assert f"{role} {fragment}" in err


def test_state_role_that_is_not_a_mapping_is_rejected(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    role = next(iter(engine.ROLE_ENGINES))
    err = _error_for_state(root, {role: "claude"}, capsys)
    assert role in err


def _paused_gate(root: Path, eng: str, kinds: tuple[str, ...]) -> QuotaGate:
    gate = QuotaGate(state_path=root / "quota-gate.json")
    now = datetime.now(timezone.utc)
    for kind in kinds:
        gate.report(
            engine=eng,
            status="paused",
            observed_at=now,
            resume_at=now + timedelta(hours=1),
            reason="test pause",
            kind=kind,
        )
    return gate


def _sources(gate: QuotaGate, eng: str) -> set[str]:
    state = gate.snapshot().engines.get(eng)
    return {s.kind for s in state.sources} if state else set()


def test_clear_removes_all_pause_sources(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = _paused_gate(root, "claude", ("manual", "failure"))
    assert _sources(gate, "claude") == {"manual", "failure"}
    assert engine.main(["clear", "claude"]) == 0
    out = capsys.readouterr().out
    assert "engine=claude" in out and "cleared=all" in out
    assert _sources(gate, "claude") == set()


def test_clear_with_kind_removes_only_that_kind(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = _paused_gate(root, "claude", ("manual", "failure"))
    assert engine.main(["clear", "claude", "--kind", "manual"]) == 0
    assert "cleared=kind=manual" in capsys.readouterr().out
    assert _sources(gate, "claude") == {"failure"}


def _fence_lines(text: str) -> list[str]:
    lines = text.splitlines()
    assert lines.count("```ghdag") == 1
    start = lines.index("```ghdag")
    end = lines.index("```", start + 1)
    return lines[start + 1 : end]


def test_reply_block_ok_and_failed_have_status_and_code() -> None:
    for outcome in ("ok", "failed"):
        sink = io.StringIO()
        engine.write_reply_block(sink, outcome=outcome, code="SOME_CODE")
        assert _fence_lines(sink.getvalue()) == [f"status: {outcome}", "code: SOME_CODE"]


def test_reply_block_wait_quota_has_engines_after_and_reason() -> None:
    sink = io.StringIO()
    engine.write_reply_block(
        sink,
        outcome="wait_quota",
        engines=["claude", "codex"],
        after="2030-01-01T00:00:00Z",
        reason="quota hit",
    )
    assert _fence_lines(sink.getvalue()) == [
        "status: wait_quota",
        "engines: [claude, codex]",
        "after: 2030-01-01T00:00:00Z",
        "reason: quota hit",
    ]


def test_reply_block_starts_on_new_line_and_rejected_has_reason() -> None:
    sink = io.StringIO()
    sink.write("partial output")
    engine.write_reply_block(sink, outcome="rejected", reason="not allowed")
    text = sink.getvalue()
    assert text.startswith("partial output\n")
    assert _fence_lines(text) == ["status: rejected", "reason: not allowed"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "ok"},
        {"outcome": "failed"},
        {"outcome": "wait_quota"},
        {"outcome": "wait_slot"},
        {"outcome": "wait_slot", "engines": ["claude"], "after": "x"},
        {"outcome": "rejected"},
        {"outcome": "rejected", "reason": "r", "code": "C"},
        {"outcome": "unknown"},
    ],
)
def test_reply_block_rejects_missing_or_forbidden_fields(kwargs: dict) -> None:
    sink = io.StringIO()
    with pytest.raises(ValueError):
        engine.write_reply_block(sink, **kwargs)
    assert sink.getvalue() == ""
