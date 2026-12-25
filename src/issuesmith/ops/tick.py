"""One pass of the periodic commands over the current line and every ``line_configs`` line."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from issuesmith import env
from issuesmith.config import (
    ConfigError,
    current_config_path,
    get_config,
    load_config,
)

STEPS: tuple[tuple[str, ...], ...] = (
    ("queue", "tick"),
    ("observe", "--apply"),
    ("andon", "auto-answer", "--apply"),
    ("lanes", "check", "--apply"),
    ("main-health",),
)

_LANES_STEP = ("lanes", "check", "--apply")


@dataclass(frozen=True)
class Line:
    name: str
    config_path: Path


def collect_lines() -> list[Line]:
    """Current config first, then ``line_configs`` in mapping order, one entry per file."""
    cfg = get_config()
    lines = [Line(cfg.workflow_name(), current_config_path())]
    seen = {lines[0].config_path}
    for name, path in cfg.line_configs.items():
        resolved = Path(path).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        lines.append(Line(name, resolved))
    return lines


def run_child(config_path: Path, args: Sequence[str]) -> int:
    return subprocess.run(
        [sys.executable, "-m", "issuesmith", *args],
        env=env.config_child_env(config_path),
        check=False,
    ).returncode


def run_pass(runner: Callable[[Path, Sequence[str]], int] | None = None) -> int:
    run = runner or run_child
    failed = False
    for index, line in enumerate(collect_lines()):
        if index == 0:
            lanes = get_config().paths.lanes
        else:
            try:
                lanes = load_config(line.config_path).paths.lanes
            except ConfigError as exc:
                print(f"tick: {line.name}: config failed: {exc.message}", file=sys.stderr)
                failed = True
                continue
        for step in STEPS:
            if step == _LANES_STEP and lanes is None:
                continue
            code = run(line.config_path, step)
            if code != 0:
                print(
                    f"tick: {line.name}: {' '.join(step)} failed (exit {code})",
                    file=sys.stderr,
                )
                failed = True
    return 1 if failed else 0
