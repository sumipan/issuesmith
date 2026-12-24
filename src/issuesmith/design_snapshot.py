"""Design fingerprint recorded per worktree; detects design edits before resume."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from issuesmith.body_editor import get_section
from issuesmith.config import get_config

__all__ = [
    "compare_snapshot",
    "fingerprint",
    "snapshot_path",
    "write_snapshot",
]

_SNAPSHOT_NAME = "issuesmith-design.json"
_VERSION = 1
_CHECKBOX_RE = re.compile(r"^- \[[ xX]\] ")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

SnapshotState = Literal["missing", "match", "mismatch", "invalid"]


def _normalize(text: str) -> str:
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        lines.append(_CHECKBOX_RE.sub("- ", line, count=1))
    return "\n".join(lines)


def fingerprint(body: str) -> str:
    """SHA-256 hex digest of the normalized Design and Acceptance Criteria sections."""
    sections = get_config().sections
    pairs = []
    for key in ("design", "acceptance_criteria"):
        heading = sections[key]
        pairs.append([heading, _normalize(get_section(body, heading) or "")])
    payload = json.dumps(pairs, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def snapshot_path(worktree: Path) -> Path:
    """Location of the record inside the worktree's private git directory."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--git-path", _SNAPSHOT_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise OSError(f"git rev-parse --git-path failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise OSError(f"git rev-parse --git-path failed in {worktree}: {detail}")
    path = Path(proc.stdout.strip())
    if not path.is_absolute():
        path = Path(worktree) / path
    return path


def write_snapshot(worktree: Path, body: str) -> None:
    """Record the design fingerprint once; an existing record is kept."""
    path = snapshot_path(worktree)
    if path.exists():
        return
    data = json.dumps({"version": _VERSION, "digest": fingerprint(body)}) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=f".{_SNAPSHOT_NAME}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def compare_snapshot(worktree: Path, body: str) -> SnapshotState:
    """Compare the recorded fingerprint of ``worktree`` with ``body``."""
    if not Path(worktree).is_dir():
        return "missing"
    try:
        path = snapshot_path(worktree)
    except OSError:
        return "missing"
    if not path.exists():
        return "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return "invalid"
    if not isinstance(data, dict):
        return "invalid"
    version = data.get("version")
    digest = data.get("digest")
    if type(version) is not int or version != _VERSION:
        return "invalid"
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        return "invalid"
    return "match" if digest == fingerprint(body) else "mismatch"
