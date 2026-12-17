"""tests for unified issuesmith CLI, packaging, and aliases (#2827 / #2821)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"

_MINIMAL_PHASES = [
    {"name": "draft", "role": "design", "entry_step": "b1", "handler": "brushup"},
]


def _subprocess_config_path(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "issuesmith-cli.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/cli", "phases": _MINIMAL_PHASES}),
        encoding="utf-8",
    )
    return cfg_path


def _pythonpath() -> str:
    existing = os.environ.get("PYTHONPATH", "")
    return str(SRC_PATH) + (f":{existing}" if existing else "")


def _run_module(
    *args: str,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
    warn_default: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": _pythonpath()}
    if warn_default:
        env["PYTHONWARNINGS"] = "default::DeprecationWarning"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "issuesmith", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


def test_engine_show_runs(tmp_path: Path) -> None:
    cfg_env = {"ISSUESMITH_CONFIG": str(_subprocess_config_path(tmp_path))}
    via_cli = _run_module("engine", "show", extra_env=cfg_env)
    assert via_cli.returncode == 0, via_cli.stderr
    assert via_cli.stdout.strip()


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["nosuch"], "UNKNOWN_COMMAND"),
        (["andon", "list", "--bogus"], "UNKNOWN_ARGUMENT"),
        (["config", "show", "--bogus"], "UNKNOWN_ARGUMENT"),
        (["andon", "answer"], "MISSING_ARGUMENT"),
        (["queue", "status", "--bogus"], "UNKNOWN_ARGUMENT"),
        (["engine", "show", "--bogus"], "UNKNOWN_ARGUMENT"),
        (["metrics", "rework", "--bogus"], "UNKNOWN_ARGUMENT"),
        (["publish"], "MISSING_ARGUMENT"),
        (["version-bump"], "MISSING_ARGUMENT"),
        (["queue", "nosuch"], "UNKNOWN_COMMAND"),
    ],
)
def test_usage_errors_exit_2_with_code_and_hint(capsys, argv: list[str], code: str) -> None:
    """#6779: usage errors use the shared CLI error contract."""
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert lines[0].startswith(f"error[{code}]:")
    assert any(ln.startswith("hint:") for ln in lines)
    assert "issuesmith.queue" not in err
    assert "python3 -m issuesmith" not in err


def test_queue_runtime_errors_have_code(tmp_path: Path, capsys) -> None:
    """refs sumipan/nexus#7157: queue runtime failures use error codes."""
    from issuesmith import cli

    qp = tmp_path / "queue.jsonl"
    sp = tmp_path / "state.json"
    lp = tmp_path / "lock"
    paths = [
        "--queue-path",
        str(qp),
        "--state-path",
        str(sp),
        "--lock-path",
        str(lp),
    ]

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["queue", *paths, "release", "--issue", "999999"])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[NOT_FOUND]:")

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["queue", *paths, "dequeue", "--request-id", "missing", "--reason", "x"])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[NOT_FOUND]:")


def test_resume_in_handlers() -> None:
    from issuesmith.cli import _HANDLERS
    assert "resume" in _HANDLERS


def test_resume_in_usage() -> None:
    from issuesmith.cli import _USAGE
    lines = _USAGE.splitlines()
    standalone = [ln for ln in lines if "resume" in ln and "milestone" not in ln]
    assert standalone, "resume not listed as standalone command in _USAGE"


def test_recover_unknown_subcommand_exits_nonzero(tmp_path: Path) -> None:
    cfg_env = {"ISSUESMITH_CONFIG": str(_subprocess_config_path(tmp_path))}
    proc = _run_module("recover", "1", extra_env=cfg_env, check=False)
    assert proc.returncode != 0


def test_recover_not_in_handlers() -> None:
    from issuesmith.cli import _HANDLERS

    assert "recover" not in _HANDLERS


_REMOVED_COMMAND_HELP = (
    ["queue", "migrate", "--help"],
    ["milestone", "prune", "--help"],
    ["lanes", "report", "--help"],
    ["smoke", "--help"],
    ["andon", "show", "--help"],
    ["andon", "note", "--help"],
)

_KEPT_COMMAND_HELP = (
    ["queue", "release", "--help"],
    ["queue", "audit", "--help"],
    ["queue", "doctor", "--help"],
    ["milestone", "status", "--help"],
    ["milestone", "consolidate", "--help"],
    ["config", "show", "--help"],
    ["lanes", "check", "--help"],
    ["main-health", "--help"],
)

_REMOVED_COMMAND_TEXT = (
    "issuesmith smoke",
    "queue migrate",
    "milestone prune",
    "lanes report",
    "andon show",
    "andon note",
    "ops.smoke",
)


def _queue_paths(tmp_path: Path) -> list[str]:
    qp = tmp_path / "queue.jsonl"
    sp = tmp_path / "state.json"
    lp = tmp_path / "lock"
    return ["--queue-path", str(qp), "--state-path", str(sp), "--lock-path", str(lp)]


def _cli_argv(tmp_path: Path, argv: list[str]) -> list[str]:
    if argv[0] != "queue":
        return argv
    return [argv[0], *_queue_paths(tmp_path), *argv[1:]]


@pytest.mark.parametrize("argv", _REMOVED_COMMAND_HELP)
def test_removed_commands_are_rejected(tmp_path: Path, argv: list[str]) -> None:
    """Refs #8466: removed subcommands must not expose --help (exit 0)."""
    cfg_env = {"ISSUESMITH_CONFIG": str(_subprocess_config_path(tmp_path))}
    proc = _run_module(*_cli_argv(tmp_path, argv), extra_env=cfg_env, check=False)
    assert proc.returncode != 0


@pytest.mark.parametrize("argv", _KEPT_COMMAND_HELP)
def test_kept_commands_help_exit_0(tmp_path: Path, argv: list[str]) -> None:
    """Refs #8466: supported commands keep --help on exit 0."""
    cfg_env = {"ISSUESMITH_CONFIG": str(_subprocess_config_path(tmp_path))}
    proc = _run_module(*_cli_argv(tmp_path, argv), extra_env=cfg_env, check=False)
    assert proc.returncode == 0


def test_src_has_no_removed_command_text() -> None:
    """Refs #8466: removed CLI strings must not appear under src/issuesmith."""
    root = SRC_PATH / "issuesmith"
    hits: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for phrase in _REMOVED_COMMAND_TEXT:
            if phrase in text:
                hits.append((str(path.relative_to(REPO_ROOT)), phrase))
    assert hits == []


def test_gen_live_is_unknown_command(tmp_path: Path) -> None:
    """Refs #8460 AC1."""
    cfg_env = {"ISSUESMITH_CONFIG": str(_subprocess_config_path(tmp_path))}
    proc = _run_module("gen-live", extra_env=cfg_env, check=False)
    assert proc.returncode == 2
    lines = [ln for ln in proc.stderr.splitlines() if ln.strip()]
    assert lines[0] == "error[UNKNOWN_COMMAND]: unknown command: gen-live"


def test_gen_live_not_in_usage_or_handlers() -> None:
    """Refs #8460 AC2."""
    from issuesmith.cli import _HANDLERS, _USAGE

    assert "gen-live" not in _HANDLERS
    assert "gen-live" not in _USAGE


def test_tier_command_still_registered() -> None:
    """Refs #8460 AC4: host B1 still calls `issuesmith tier`."""
    from issuesmith.cli import _HANDLERS

    assert "tier" in _HANDLERS


def test_gen_live_dispatch_module_removed() -> None:
    """Refs #8460 AC3."""
    path = SRC_PATH / "issuesmith" / "ops" / "gen_live_dispatch.py"
    assert not path.is_file()


def test_labels_reset_uses_forge_and_prints_removed_labels(monkeypatch, capsys) -> None:
    """Refs #10172: labels reset calls reset_issue with forge client and issue number."""
    from issuesmith.cli import _cmd_labels

    forge = object()
    calls: list[tuple[object, int]] = []

    def fake_get_forge():
        return forge

    def fake_reset_issue(client, issue_number: int):
        calls.append((client, issue_number))
        return [], ["issuesmith:draft-running"]

    monkeypatch.setattr("ghdag.forge.get_forge", fake_get_forge)
    monkeypatch.setattr("issuesmith.ops.labels.reset_issue", fake_reset_issue)

    assert _cmd_labels(["reset", "10155"]) == 0
    assert calls == [(forge, 10155)]
    out = capsys.readouterr().out
    assert out == "issuesmith:draft-running\n"


def test_dispatch_sets_caller_step_env_for_python_steps(monkeypatch) -> None:
    import os

    from issuesmith.cli import _cmd_dispatch
    from issuesmith.worktree import CALLER_STEP_ENV_VAR

    seen: list[str | None] = []

    def fake_dispatch(argv: list[str]) -> int:
        seen.append(os.environ.get(CALLER_STEP_ENV_VAR))
        return 0

    # The publish step runs this suite with the caller step already exported.
    monkeypatch.delenv(CALLER_STEP_ENV_VAR, raising=False)
    monkeypatch.setattr("issuesmith.ops.dispatch.main", fake_dispatch)
    assert _cmd_dispatch(["p0", "issue_number=1"]) == 0
    assert seen == ["p0"]
    assert os.environ.get(CALLER_STEP_ENV_VAR) is None


def test_gate_command_is_unknown(capsys) -> None:
    """Refs #8483 — the legacy `gate` top-level command is no longer registered."""
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["gate", "design_lint", "1"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[UNKNOWN_COMMAND]:")


def test_main_formats_issuesmith_error_for_text(monkeypatch, capsys) -> None:
    """refs #8127: IssuesmithError is formatted on stderr without traceback."""
    from issuesmith import cli
    from issuesmith.errors import IssuesmithError

    def _raise(_argv: list[str]) -> int:
        raise IssuesmithError("missing thing", code="NOT_FOUND", hint="check id")

    monkeypatch.setitem(cli._HANDLERS, "verify", _raise)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["verify", "step"])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0] == "error[NOT_FOUND]: missing thing"
    assert lines[1] == "hint: check id"
    assert not err.strip().startswith("Traceback")


def test_main_formats_issuesmith_error_for_json(monkeypatch, capsys) -> None:
    """refs #8127: --json failures emit one JSON object on stdout."""
    import json

    from issuesmith import cli
    from issuesmith.errors import IssuesmithError

    def _raise(_argv: list[str]) -> int:
        raise IssuesmithError("bad", code="FAILED", hint="retry")

    monkeypatch.setitem(cli._HANDLERS, "verify", _raise)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["verify", "step", "--json"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out.strip())
    assert payload == {
        "error": {"code": "FAILED", "message": "bad", "hint": "retry"},
    }


def test_verify_missing_step_id_uses_contract(capsys) -> None:
    """refs #8127: verify without step id uses MISSING_ARGUMENT contract."""
    from issuesmith import cli

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["verify"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert lines[0].startswith("error[MISSING_ARGUMENT]:")
    assert any(ln.startswith("hint:") for ln in lines)


def test_main_health_error_exits_one(monkeypatch, capsys, tmp_path: Path) -> None:
    """refs #8127: MainHealthError infrastructure failure exits with FAILED (1)."""
    from issuesmith import cli
    from issuesmith.observe.main_health import MainHealthError

    worktree = tmp_path / "wt"
    worktree.mkdir()

    class _MainHealth:
        def __init__(self) -> None:
            self.worktree = worktree

    class _Observe:
        def __init__(self) -> None:
            self.main_health = _MainHealth()

    class _Paths:
        def __init__(self) -> None:
            self.queue_state = tmp_path / "queue-state.json"

    class _Cfg:
        def __init__(self) -> None:
            self.observe = _Observe()
            self.root = tmp_path
            self.paths = _Paths()

    def _boom(_mh, _path, repo_root=None):
        raise MainHealthError("git fetch failed")

    monkeypatch.setattr("issuesmith.config.get_config", _Cfg)
    monkeypatch.setattr("issuesmith.observe.main_health.check", _boom)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["main-health"])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[FAILED]:")


