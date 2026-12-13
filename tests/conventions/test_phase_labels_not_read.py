"""Structural guard: phase-axis labels are not read outside projection and label writers (#9446)."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "issuesmith"
_ALLOWED_STATE_FROM_LABELS = {
    _SRC / "projection.py",
    _SRC / "ops" / "labels.py",
}
_ALLOWED_PHASE_LABELS_CALL = {
    _SRC / "config.py",
    _SRC / "queue.py",
    _SRC / "verbs" / "children.py",
}
_SUFFIX_PATTERNS = ("-ready", "-running", "-done")


def _py_files() -> list[Path]:
    return sorted(_SRC.rglob("*.py"))


def _violations_state_from_labels(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        if path in _ALLOWED_STATE_FROM_LABELS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "state_from_labels":
                out.append(f"{path}:{node.lineno}")
    return out


def _violations_phase_labels(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        if path in _ALLOWED_PHASE_LABELS_CALL:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "phase_labels"
            ):
                out.append(f"{path}:{node.lineno}")
    return out


def _violations_suffix_reads(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in {"endswith", "removesuffix"}:
                    continue
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if any(arg.value.endswith(s) for s in _SUFFIX_PATTERNS):
                            out.append(f"{path}:{node.lineno}")
    return out


def test_phase_label_reads_are_confined(tmp_path: Path) -> None:
    """Refs #9446."""
    repo_files = _py_files()
    assert _violations_state_from_labels(repo_files) == []
    assert _violations_phase_labels(repo_files) == []
    assert _violations_suffix_reads(repo_files) == []

    sample_dir = tmp_path / "samples"
    sample_dir.mkdir()
    samples = {
        "state.py": textwrap.dedent(
            """
            from issuesmith.projection import state_from_labels
            state_from_labels([], cfg)
            """
        ),
        "phase.py": textwrap.dedent(
            """
            cfg.phase_labels("draft")
            """
        ),
        "suffix.py": textwrap.dedent(
            """
            label.endswith("-ready")
            """
        ),
    }
    sample_paths: list[Path] = []
    for name, source in samples.items():
        path = sample_dir / name
        path.write_text(source, encoding="utf-8")
        sample_paths.append(path)
    try:
        assert len(_violations_state_from_labels(sample_paths)) == 1
        assert len(_violations_phase_labels(sample_paths)) == 1
        assert len(_violations_suffix_reads(sample_paths)) == 1
    finally:
        for path in sample_paths:
            path.unlink(missing_ok=True)
