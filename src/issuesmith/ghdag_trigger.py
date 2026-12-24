"""Build the ``python -m ghdag trigger`` argv and cwd from config."""

from __future__ import annotations

import sys
from pathlib import Path

from issuesmith.config import IssuesmithConfig


def ghdag_trigger_command(
    cfg: IssuesmithConfig,
    issue: int,
    handler: str,
    *,
    workflow: str | None = None,
    exec_jsonl: Path | None = None,
    redispatch_reason: str | None = None,
) -> tuple[list[str], Path]:
    """Return ``(argv, cwd)`` for ``ghdag trigger``; callers run the subprocess."""
    argv = [
        sys.executable,
        "-m",
        "ghdag",
        "trigger",
        str(issue),
        "--handler",
        handler,
        "--workflow",
        workflow or cfg.workflow_name(),
        "--workflows-dir",
        str(cfg.paths.workflow.parent.parent),
        "--exec-jsonl",
        str(exec_jsonl or cfg.paths.exec_jsonl),
    ]
    if redispatch_reason is not None:
        argv += ["--redispatch", "--reason", redispatch_reason]
    return argv, cfg.root
