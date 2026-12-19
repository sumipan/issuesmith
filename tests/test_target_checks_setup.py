"""Target-repo setup declaration (.issuesmith/checks.yaml setup) — refs #8281."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

import issuesmith.target_checks as target_checks
from issuesmith.gates.command import run_command
from issuesmith.target_checks import (
    CHECKS_RELPATH,
    TargetSetupError,
    child_env,
    ensure_setup,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _init_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-b", "main")
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "T")
    (wt / "README.md").write_text("init\n", encoding="utf-8")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "init")
    return wt


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / CHECKS_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_ensure_setup_runs_once_and_returns_abs_path(tmp_path: Path) -> None:
    """Refs #8281 AC1 — setup command runs once; path entries are absolute."""
    worktree = _init_worktree(tmp_path)
    _write_checks(
        worktree,
        {
            "setup": {
                "command": [
                    "python3",
                    "-c",
                    "open('made.txt', 'a').write('x')",
                ],
                "path": ["bin"],
            },
        },
    )
    first = ensure_setup(worktree)
    second = ensure_setup(worktree)
    assert first == second == (worktree.resolve() / "bin",)
    assert (worktree / "made.txt").read_text(encoding="utf-8") == "x"


def test_ensure_setup_reruns_when_input_changes(tmp_path: Path) -> None:
    """Refs #8281 AC2 — input content change invalidates setup stamp and re-runs."""
    worktree = _init_worktree(tmp_path)
    inp = worktree / "stamp.txt"
    inp.write_text("a", encoding="utf-8")
    _write_checks(
        worktree,
        {
            "setup": {
                "command": [
                    "python3",
                    "-c",
                    "open('made.txt', 'a').write('x')",
                ],
                "inputs": ["stamp.txt"],
            },
        },
    )
    ensure_setup(worktree)
    inp.write_text("b", encoding="utf-8")
    ensure_setup(worktree)
    assert (worktree / "made.txt").read_text(encoding="utf-8") == "xx"


def test_ensure_setup_nonzero_exit_raises(tmp_path: Path) -> None:
    """Refs #8281 AC3 — nonzero setup exit becomes TargetSetupError (CommandStartError)."""
    worktree = _init_worktree(tmp_path)
    _write_checks(
        worktree,
        {
            "setup": {
                "command": ["python3", "-c", "raise SystemExit(1)"],
            },
        },
    )
    with pytest.raises(TargetSetupError) as exc_info:
        ensure_setup(worktree)
    assert isinstance(exc_info.value, TargetSetupError)
    assert "1" in str(exc_info.value)


def test_child_env_drops_virtual_env_when_it_points_at_issuesmith_prefix() -> None:
    """Refs #8719 AC1 — child_env strips VIRTUAL_ENV matching issuesmith sys.prefix."""
    result = child_env({"VIRTUAL_ENV": sys.prefix, "PATH": "/usr/bin"}, ())
    assert "VIRTUAL_ENV" not in result


def test_child_env_keeps_virtual_env_when_it_points_elsewhere(tmp_path: Path) -> None:
    """Refs #8719 AC2 — child_env keeps VIRTUAL_ENV when it is not issuesmith's prefix."""
    other = str(tmp_path / "other-venv")
    result = child_env({"VIRTUAL_ENV": other, "PATH": "/usr/bin"}, ())
    assert result["VIRTUAL_ENV"] == other


def test_child_env_passes_through_base_when_no_path_prefixes() -> None:
    """Refs #8719 AC3 — empty path_prefixes leaves base unchanged (no VIRTUAL_ENV)."""
    base = {"PATH": "/usr/bin"}
    assert child_env(base, ()) == base


def test_child_env_prepends_setup_path_to_path(tmp_path: Path) -> None:
    """Refs #8719 AC4 — setup.path directories lead PATH in child_env."""
    bin_dir = tmp_path / "bin"
    result = child_env({"PATH": "/usr/bin"}, (bin_dir,))
    assert result["PATH"] == str(bin_dir) + os.pathsep + "/usr/bin"


def test_run_command_does_not_expose_host_virtual_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8719 AC5 — run_command child does not see issuesmith VIRTUAL_ENV."""
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    worktree = _init_worktree(tmp_path)
    rc, output = run_command(
        worktree,
        [
            "python3",
            "-c",
            "import os; print(os.environ.get('VIRTUAL_ENV', 'ABSENT'))",
        ],
    )
    assert rc == 0
    assert output.strip() == "ABSENT"


def test_setup_command_does_not_expose_host_virtual_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8719 AC6 — setup.command child does not see issuesmith VIRTUAL_ENV."""
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    worktree = _init_worktree(tmp_path)
    _write_checks(
        worktree,
        {
            "setup": {
                "command": [
                    "python3",
                    "-c",
                    "import os; open('venv.txt', 'w').write("
                    "'無し' if 'VIRTUAL_ENV' not in os.environ else '有り')",
                ],
            },
        },
    )
    ensure_setup(worktree)
    assert (worktree / "venv.txt").read_text(encoding="utf-8") == "無し"


def test_run_command_prepends_setup_path(tmp_path: Path) -> None:
    """Refs #8281 AC5 — run_command puts declared setup.path first on PATH."""
    worktree = _init_worktree(tmp_path)
    bin_dir = worktree / "bin"
    bin_dir.mkdir()
    _write_checks(worktree, {"setup": {"path": ["bin"]}})
    rc, output = run_command(
        worktree,
        ["python3", "-c", "import os; print(os.environ['PATH'])"],
    )
    assert rc == 0
    first = output.strip().split(":")[0]
    assert first == str(bin_dir.resolve())


def _append_setup_run_script(target: str) -> list[str]:
    return [
        "python3",
        "-c",
        f"open({target!r}, 'a').write('x')",
    ]


def _patch_concurrent_flock(
    monkeypatch: pytest.MonkeyPatch,
    waiter_at_flock: threading.Event,
) -> None:
    real_flock = fcntl.flock
    lock_ex_count = 0

    def counting_flock(fd: int, op: int) -> None:
        nonlocal lock_ex_count
        if op == fcntl.LOCK_EX:
            lock_ex_count += 1
            if lock_ex_count == 2:
                waiter_at_flock.set()
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", counting_flock)


def test_concurrent_callers_share_one_setup_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9857 — overlapping ensure_setup calls share one setup command run."""
    worktree = _init_worktree(tmp_path)
    setup_cmd = _append_setup_run_script("setup-runs.txt")
    _write_checks(
        worktree,
        {"setup": {"command": setup_cmd, "path": ["bin"]}},
    )
    expected = (worktree.resolve() / "bin",)

    waiter_at_flock = threading.Event()
    waiter_finished = threading.Event()
    _patch_concurrent_flock(monkeypatch, waiter_at_flock)

    real_run = subprocess.run
    second_started = False
    second_result: list[tuple[Path, ...]] = []
    second_error: list[BaseException] = []

    def gated_run(*args, **kwargs):
        nonlocal second_started
        cmd = args[0] if args else kwargs.get("args")
        cwd = kwargs.get("cwd")
        if (
            not second_started
            and cwd == str(worktree)
            and cmd is not None
            and list(cmd) == setup_cmd
        ):
            second_started = True

            def _second() -> None:
                try:
                    second_result.append(ensure_setup(worktree))
                except BaseException as exc:
                    second_error.append(exc)
                finally:
                    waiter_finished.set()
                    waiter_at_flock.set()

            threading.Thread(target=_second, daemon=True).start()
            waiter_at_flock.wait()
        return real_run(*args, **kwargs)

    monkeypatch.setattr(target_checks.subprocess, "run", gated_run)

    first = ensure_setup(worktree)
    waiter_finished.wait()

    assert not second_error
    assert second_result == [expected]
    assert first == expected
    assert (worktree / "setup-runs.txt").read_text(encoding="utf-8") == "x"


def test_waiting_caller_runs_setup_after_holder_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9857 — waiter reruns setup after holder's command fails."""
    worktree = _init_worktree(tmp_path)
    setup_cmd = [
        "python3",
        "-c",
        "import pathlib; p=pathlib.Path('setup-runs.txt'); "
        "n=len(p.read_text()) if p.exists() else 0; "
        "p.write_text('x'*(n+1)); raise SystemExit(1 if n == 0 else 0)",
    ]
    _write_checks(worktree, {"setup": {"command": setup_cmd}})

    waiter_at_flock = threading.Event()
    waiter_finished = threading.Event()
    _patch_concurrent_flock(monkeypatch, waiter_at_flock)

    real_run = subprocess.run
    second_started = False
    second_result: list[tuple[Path, ...]] = []
    second_error: list[BaseException] = []

    def gated_run(*args, **kwargs):
        nonlocal second_started
        cmd = args[0] if args else kwargs.get("args")
        cwd = kwargs.get("cwd")
        if (
            not second_started
            and cwd == str(worktree)
            and cmd is not None
            and list(cmd) == setup_cmd
        ):
            second_started = True

            def _second() -> None:
                try:
                    second_result.append(ensure_setup(worktree))
                except BaseException as exc:
                    second_error.append(exc)
                finally:
                    waiter_finished.set()
                    waiter_at_flock.set()

            threading.Thread(target=_second, daemon=True).start()
            waiter_at_flock.wait()
        return real_run(*args, **kwargs)

    monkeypatch.setattr(target_checks.subprocess, "run", gated_run)

    with pytest.raises(TargetSetupError):
        ensure_setup(worktree)
    waiter_finished.wait()

    assert not second_error
    assert second_result == [()]
    assert (worktree / "setup-runs.txt").read_text(encoding="utf-8") == "xx"


def test_linked_worktrees_do_not_wait_for_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9857 — linked worktrees use separate setup locks and do not block."""
    worktree1 = _init_worktree(tmp_path)
    worktree2 = tmp_path / "wt2"
    _git(worktree1, "worktree", "add", str(worktree2), "-b", "linked")

    slow_cmd = _append_setup_run_script("wt1-setup.txt")
    fast_cmd = _append_setup_run_script("wt2-setup.txt")
    _write_checks(worktree1, {"setup": {"command": slow_cmd}})
    _write_checks(worktree2, {"setup": {"command": fast_cmd}})

    wt1_in_setup = threading.Event()
    wt2_done = threading.Event()
    real_run = subprocess.run

    def gated_run(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        cwd = kwargs.get("cwd")
        if cwd == str(worktree1) and cmd is not None and list(cmd) == slow_cmd:
            wt1_in_setup.set()
            wt2_done.wait()
        return real_run(*args, **kwargs)

    monkeypatch.setattr(target_checks.subprocess, "run", gated_run)

    wt1_error: list[BaseException] = []

    def _run_wt1() -> None:
        try:
            ensure_setup(worktree1)
        except BaseException as exc:
            wt1_error.append(exc)

    holder = threading.Thread(target=_run_wt1, daemon=True)
    holder.start()
    wt1_in_setup.wait()

    second = ensure_setup(worktree2)
    assert second == ()
    assert (worktree2 / "wt2-setup.txt").is_file()
    wt2_done.set()
    holder.join()
    assert not wt1_error
    assert (worktree1 / "wt1-setup.txt").is_file()


def test_current_stamp_needs_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9857 — valid setup stamp skips locking even when flock would fail."""
    worktree = _init_worktree(tmp_path)
    marker_name = "ran.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
                "path": ["bin"],
            },
        },
    )
    declared = target_checks.load_target_checks(worktree)
    assert declared is not None
    key = target_checks._setup_cache_key(worktree, declared.setup.inputs)
    marker = target_checks._setup_marker_path(worktree)
    target_checks._write_setup_stamp(marker, key)

    def broken_flock(fd: int, op: int) -> None:
        raise OSError(errno.ENOTSUP, "flock disabled in test")

    monkeypatch.setattr(fcntl, "flock", broken_flock)

    paths = ensure_setup(worktree)
    assert paths == (worktree.resolve() / "bin",)
    assert not (worktree / marker_name).exists()


def _setup_run_count(worktree: Path, marker: str = "setup-runs.txt") -> int:
    path = worktree / marker
    return len(path.read_text(encoding="utf-8")) if path.is_file() else 0


def test_stamp_without_key_command_keeps_todays_key(tmp_path: Path) -> None:
    """Refs #10364 AC1 — stamp without key_output skips setup when key_command is absent."""
    worktree = _init_worktree(tmp_path)
    marker_name = "setup-runs.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
            },
        },
    )
    checks_bytes = (worktree / CHECKS_RELPATH).read_bytes()
    key = hashlib.sha256(checks_bytes).hexdigest()
    marker = target_checks._setup_marker_path(worktree)
    target_checks._write_setup_stamp(marker, key)

    ensure_setup(worktree)
    assert _setup_run_count(worktree) == 0


def test_key_command_output_change_reruns_setup(tmp_path: Path) -> None:
    """Refs #10364 AC2 — key_command stdout change reruns setup once more."""
    worktree = _init_worktree(tmp_path)
    (worktree / "ver.txt").write_text("a", encoding="utf-8")
    marker_name = "setup-runs.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
                "key_command": ["sh", "-c", "cat ver.txt"],
            },
        },
    )
    ensure_setup(worktree)
    ensure_setup(worktree)
    assert _setup_run_count(worktree) == 1
    (worktree / "ver.txt").write_text("b", encoding="utf-8")
    ensure_setup(worktree)
    assert _setup_run_count(worktree) == 2


def test_failing_key_command_reuses_existing_setup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #10364 AC3 — failed key_command reuses stamp without rerunning setup."""
    worktree = _init_worktree(tmp_path)
    (worktree / "ver.txt").write_text("a", encoding="utf-8")
    marker_name = "setup-runs.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
                "key_command": ["sh", "-c", "cat ver.txt"],
            },
        },
    )
    ensure_setup(worktree)
    (worktree / "ver.txt").unlink()
    ensure_setup(worktree)
    assert _setup_run_count(worktree) == 1
    err = capsys.readouterr().err
    matching = [
        line
        for line in err.splitlines()
        if "setup key_command failed" in line and "reusing existing setup" in line
    ]
    assert len(matching) == 1


def test_timed_out_key_command_reuses_existing_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #10364 AC4 — timed out key_command reuses stamp and does not hang."""
    monkeypatch.setattr(target_checks, "_SETUP_KEY_COMMAND_TIMEOUT_SEC", 0.5)
    worktree = _init_worktree(tmp_path)
    marker_name = "setup-runs.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
                "key_command": [
                    "sh",
                    "-c",
                    "if [ -f slow ]; then sleep 5; fi; echo v",
                ],
            },
        },
    )
    ensure_setup(worktree)
    (worktree / "slow").write_text("", encoding="utf-8")
    started = time.monotonic()
    ensure_setup(worktree)
    assert time.monotonic() - started < 5.0
    assert _setup_run_count(worktree) == 1
    err = capsys.readouterr().err
    assert any(
        "setup key_command failed" in line and "timed out" in line
        for line in err.splitlines()
    )


def test_failing_key_command_without_stamp_runs_setup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Refs #10364 AC5 — failed key_command without stamp runs setup once."""
    worktree = _init_worktree(tmp_path)
    marker_name = "setup-runs.txt"
    _write_checks(
        worktree,
        {
            "setup": {
                "command": _append_setup_run_script(marker_name),
                "key_command": ["sh", "-c", "exit 3"],
            },
        },
    )
    ensure_setup(worktree)
    assert _setup_run_count(worktree) == 1
    err = capsys.readouterr().err
    assert any("running setup without its output" in line for line in err.splitlines())
    marker = target_checks._setup_marker_path(worktree)
    stamp = json.loads(marker.read_text(encoding="utf-8"))
    assert "key_output" not in stamp
