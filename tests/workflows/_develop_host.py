"""E2E helpers for develop workflow tests (issue #9148)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from issuesmith.andon import list_open

_REPO_ROOT = Path(__file__).resolve().parents[2]

_PACKAGE_FILES = _REPO_ROOT / "src" / "issuesmith" / "lines" / "develop" / "files"

_FAKE_AGENT = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    PROMPT=""
    if [[ ! -t 0 ]]; then
      PROMPT="$(cat)"
    fi
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -p|--print|--prompt)
          if [[ $# -ge 2 && "$2" != -* ]]; then
            PROMPT="$2"
            shift 2
          else
            shift
          fi
          ;;
        --model|--output-format|--sandbox)
          shift 2
          ;;
        --stream-partial-output|--force)
          shift
          ;;
        --resume)
          shift 2
          ;;
        *)
          shift
          ;;
      esac
    done
    MODE_FILE="$(dirname "$0")/fake-engine-mode"
    MODE="good"
    if [[ -f "$MODE_FILE" ]]; then
      MODE="$(cat "$MODE_FILE")"
    fi
    STATE_FILE="$(dirname "$0")/fake-engine-state"
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      git config user.email "t@example.com" 2>/dev/null || true
      git config user.name "T" 2>/dev/null || true
    fi
    if [[ "$PROMPT" == *"Review order"* ]] || [[ "$PROMPT" == *"REVIEW_PASS"* ]]; then
      case "$MODE" in
        review_repair_breaks_tests)
          REVIEW_ROUND=0
          if [[ -f "$STATE_FILE" ]]; then
            REVIEW_ROUND="$(cat "$STATE_FILE")"
          fi
          if [[ "$REVIEW_ROUND" == "0" ]]; then
            echo 1 >"$STATE_FILE"
            printf '%s\\n' '```ghdag' 'status: failed' 'code: REVIEW' '```'
            exit 1
          fi
          ;;
        review_advance_clean)
          ORIGIN="$(git remote get-url origin)"
          PUSH_DIR="$(mktemp -d)"
          if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
            git -C "$PUSH_DIR" config user.email "t@example.com"
            git -C "$PUSH_DIR" config user.name "T"
            mkdir -p "$PUSH_DIR/src"
            printf 'OTHER = 1\\n' >"$PUSH_DIR/src/other.py"
            git -C "$PUSH_DIR" add src/other.py
            git -C "$PUSH_DIR" commit -m "advance main cleanly" || true
            git -C "$PUSH_DIR" push origin main || true
            rm -rf "$PUSH_DIR"
          fi
          ;;
        review_advance_conflict)
          ORIGIN="$(git remote get-url origin)"
          PUSH_DIR="$(mktemp -d)"
          if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
            git -C "$PUSH_DIR" config user.email "t@example.com"
            git -C "$PUSH_DIR" config user.name "T"
            printf 'VALUE = 3\\n' >"$PUSH_DIR/src/feature.py"
            git -C "$PUSH_DIR" add src/feature.py
            git -C "$PUSH_DIR" commit -m "advance main with conflict" || true
            git -C "$PUSH_DIR" push origin main || true
            rm -rf "$PUSH_DIR"
          fi
          ;;
      esac
      printf '%s\\n' '```ghdag' 'status: ok' 'code: REVIEW_PASS' '```'
      exit 0
    fi
    if [[ "$PROMPT" == *"Repair order"* ]]; then
      TARGET="src/feature.py"
      case "$MODE" in
        repair_gives_up)
          printf '%s\\n' '```ghdag' 'status: failed' 'code: REPAIR' '```'
          exit 1
          ;;
        repair_fixes_lint)
          printf 'VALUE = 2\\n' >"$TARGET"
          printf '%s\\n' \
            'from src import feature' \
            '' \
            'def test_value() -> None:' \
            '    assert feature.VALUE == 2' \
            >tests/test_feature.py
          git add src/feature.py tests/test_feature.py
          git commit -m "repair fixes lint" || true
          printf '%s\\n' '```ghdag' 'status: ok' 'code: REPAIR_DONE' '```'
          exit 0
          ;;
      esac
    fi
    TARGET="src/feature.py"
    case "$MODE" in
      bad_lint|repair_gives_up|repair_fixes_lint)
        printf 'import os\\n\\nVALUE = 2\\n' >>"$TARGET"
        git add src/feature.py
        git commit -m "fake engine change" || true
        ;;
      review_repair_breaks_tests)
        REPAIR_ROUND=0
        if [[ -f "$STATE_FILE" ]]; then
          REPAIR_ROUND="$(cat "$STATE_FILE")"
        fi
        if [[ "$REPAIR_ROUND" -ge 1 ]]; then
          printf 'VALUE = 99\\n' >"$TARGET"
          printf '%s\\n' \
            'from src import feature' \
            '' \
            'def test_value() -> None:' \
            '    assert feature.VALUE == 2' \
            >tests/test_feature.py
          git add src/feature.py tests/test_feature.py
          git commit -m "review repair breaks tests" || true
        else
          printf 'VALUE = 2\\n' >"$TARGET"
          printf '%s\\n' \
            'from src import feature' \
            '' \
            'def test_value() -> None:' \
            '    assert feature.VALUE == 2' \
            >tests/test_feature.py
          git add src/feature.py tests/test_feature.py
          git commit -m "fake engine change" || true
        fi
        ;;
      command_gate_good)
        printf '2\\n' >src/value.txt
        git add src/value.txt
        git commit -m "fake engine change" || true
        ;;
      good|review_advance_clean|review_advance_conflict)
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      autofix_lint)
        printf 'VALUE = 2   \\n' >"$TARGET"
        printf '%s\\n' \\
          'from src import feature' \\
          '' \\
          'def test_value() -> None:' \\
          '    assert feature.VALUE == 2' \\
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      autofix_tracked)
        printf 'VALUE = 2   \\n' >"$TARGET"
        printf '%s\\n' \\
          'from src import feature' \\
          '' \\
          'def test_value() -> None:' \\
          '    assert feature.VALUE == 2' \\
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        printf 'VALUE = 2\\n' >"$TARGET"
        ;;
      out_of_scope)
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        mkdir -p docs
        printf 'note\\n' >docs/note.md
        git add src/feature.py tests/test_feature.py docs/note.md
        git commit -m "fake engine change" || true
        ;;
      base_conflict)
        git rebase --abort 2>/dev/null || true
        git merge --abort 2>/dev/null || true
        ORIGIN="$(git remote get-url origin)"
        PUSH_DIR="$(mktemp -d)"
        if git clone "$ORIGIN" "$PUSH_DIR" 2>/dev/null; then
          git -C "$PUSH_DIR" config user.email "t@example.com"
          git -C "$PUSH_DIR" config user.name "T"
          printf 'VALUE = 3\\n' >"$PUSH_DIR/src/feature.py"
          git -C "$PUSH_DIR" add src/feature.py
          git -C "$PUSH_DIR" commit -m "advance main" || true
          git -C "$PUSH_DIR" push origin main || true
          rm -rf "$PUSH_DIR"
        fi
        printf 'VALUE = 2\\n' >"$TARGET"
        printf '%s\\n' \
          'from src import feature' \
          '' \
          'def test_value() -> None:' \
          '    assert feature.VALUE == 2' \
          >tests/test_feature.py
        git add src/feature.py tests/test_feature.py
        git commit -m "fake engine change" || true
        ;;
      *)
        echo "unknown mode: $MODE" >&2
        exit 1
        ;;
    esac
    if [[ "$PROMPT" == *"Repair order"* ]]; then
      printf '%s\\n' '```ghdag' 'status: ok' 'code: REPAIR_DONE' '```'
    fi
    exit 0
    """
)

def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )

def _init_feature_seed(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_feature.py").write_text(
        "from src import feature\n\n\ndef test_value():\n    assert feature.VALUE == 1\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "ref-host"\nversion = "0.0.0"\n\n'
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n\n"
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nextend-select = ["W291"]\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo / "jobs").mkdir()
    (repo / "logs").mkdir()

def _cross_repo_issue_body(target_slug: str) -> str:
    return textwrap.dedent(
        f"""\
        ```yaml
        target_repo: {target_slug}
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Task
        Bump VALUE in src/feature.py.
        """
    )

def _issue_body(*, acceptance_yaml: str | None = None) -> str:
    base = textwrap.dedent(
        """\
        ```yaml
        target_repo: example/reference-host
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Task
        Bump VALUE in src/feature.py.
        """
    )
    if acceptance_yaml is None:
        return base
    ac = (
        "## Acceptance Criteria\n\n"
        "```yaml\n"
        f"{acceptance_yaml.strip()}\n"
        "```\n"
    )
    return base + "\n" + ac

def _broken_acceptance_issue_body() -> str:
    return textwrap.dedent(
        """\
        ```yaml
        target_repo: example/reference-host
        base_branch: main
        allow_paths:
          - src/**
          - tests/**
        ```

        ## Acceptance Criteria

        ```yaml
        paths_must_exist: [
        ```
        """
    )

_RUNNER_TIMEOUT_SEC = 60.0

_RUNNER_STOP_GRACE_SEC = 10.0

def _issue_comments(client, number: int) -> list[str]:
    comments = client.get_issue_comments(number)
    return [str(c.get("body") or "") for c in comments if isinstance(c, dict)]

def _set_fake_engine_mode(host: Path, mode: str) -> None:
    (host / "bin" / "fake-engine-mode").write_text(mode, encoding="utf-8")
    state = host / "bin" / "fake-engine-state"
    if state.is_file():
        state.unlink()

def _labels(client, number: int) -> set[str]:
    raw = client.issue_get(number, fields=["labels", "state"])["labels"]
    return {lb["name"] for lb in raw if isinstance(lb, dict)}

def _watch_once(env: dict[str, str], host: Path) -> int:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ghdag",
            "watch",
            "workflows",
            "--once",
            "--exec-jsonl",
            str(host / "jobs" / "exec.jsonl"),
        ],
        cwd=host,
        env=env,
        capture_output=True,
        text=True,
    )
    return proc.returncode

_STOP_HOOKS = textwrap.dedent(
    """\
    import os
    import signal
    from pathlib import Path

    from ghdag.dag.hooks import DefaultHooks

    _UUIDS = set(os.environ["DEVELOP_LINE_TEST_UUIDS"].split(","))
    _DONE_DIR = Path(os.environ["DEVELOP_LINE_TEST_DONE_DIR"])


    class StopWhenDoneHooks(DefaultHooks):
        def __init__(self):
            self._terminal = set()

        def _mark(self, uuid):
            self._terminal.add(uuid)
            if all(u in self._terminal or (_DONE_DIR / u).exists() for u in _UUIDS):
                os.kill(os.getpid(), signal.SIGINT)

        def on_task_success(self, uuid, task, metrics):
            self._mark(uuid)

        def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
            self._mark(uuid)

        def on_task_rejected(self, uuid, task, retry_depth, is_final, metrics):
            if is_final:
                self._mark(uuid)

        def on_task_dep_failed(self, uuid, task, failed_dep):
            self._mark(uuid)

        def on_task_empty_result(self, uuid, task, stderr_text, metrics):
            self._mark(uuid)

        def on_task_cancelled(self, uuid, task):
            self._mark(uuid)


    HOOKS_CLASS = StopWhenDoneHooks
    """
)

def _stop_runner(proc: subprocess.Popen[bytes]) -> None:
    """Stop a ghdag runner started by this module; no-op if it already exited.

    SIGTERM lets the runner terminate its task process groups before exiting;
    SIGKILL is the fallback after _RUNNER_STOP_GRACE_SEC.
    """
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=_RUNNER_STOP_GRACE_SEC)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

def _run_dag_once(
    env: dict[str, str],
    host: Path,
    *,
    timeout_sec: float = _RUNNER_TIMEOUT_SEC,
    hook_modules: list[str] | None = None,
) -> None:
    """Run ``ghdag run`` until every queued task is terminal.

    Fails the test (pytest.fail) if the runner is still running after
    timeout_sec; the runner is stopped on every exit path.
    """
    exec_path = host / "jobs" / "exec.jsonl"
    if not exec_path.exists():
        return
    uuids: list[str] = []
    for line in exec_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        uuids.append(json.loads(line)["uuid"])
    done_dir = host / "jobs" / "done"
    if all((done_dir / uuid).exists() for uuid in uuids):
        return
    hooks_dir = host / "bin" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "develop_line_stop_hooks.py").write_text(_STOP_HOOKS, encoding="utf-8")
    run_env = {
        **env,
        "PYTHONPATH": f"{hooks_dir}{os.pathsep}{env.get('PYTHONPATH', '')}",
        "DEVELOP_LINE_TEST_UUIDS": ",".join(uuids),
        "DEVELOP_LINE_TEST_DONE_DIR": str(done_dir),
    }
    modules = hook_modules or [
        "issuesmith.lines.develop.hooks",
        "develop_line_stop_hooks",
    ]
    cmd = [
        sys.executable,
        "-m",
        "ghdag",
        "run",
        str(exec_path),
        "--interval-sec",
        "0.2",
    ]
    for module in modules:
        cmd.extend(["--hooks", module])
    proc = subprocess.Popen(
        cmd,
        cwd=host,
        env=run_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            unfinished = [u for u in uuids if not (done_dir / u).exists()]
            _stop_runner(proc)
            pytest.fail(
                f"ghdag run on {exec_path} did not finish within {timeout_sec}s; unfinished tasks: {unfinished!r}"
            )
    finally:
        _stop_runner(proc)

def _run_until(
    client,
    number: int,
    env: dict[str, str],
    host: Path,
    *,
    expect_done: bool = True,
    max_rounds: int = 40,
) -> str:
    for _ in range(max_rounds):
        labels = _labels(client, number)
        state = client.issue_get(number, fields=["state"])["state"]
        if "issuesmith:develop-done" in labels:
            return "done"
        if list_open(client):
            return "andon"
        if any(lb.endswith(":andon-decision") or lb == "issuesmith:andon-decision" for lb in labels):
            return "andon"
        if expect_done and state == "CLOSED" and "issuesmith:develop-done" in labels:
            return "done"
        _watch_once(env, host)
        _run_dag_once(env, host)
    return "timeout"
