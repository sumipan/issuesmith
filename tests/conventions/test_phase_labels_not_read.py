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
_ALLOWED_EXEC_RECORDS_FROM_LABELS = {
    _SRC / "ops" / "labels.py",
}
_ALLOWED_PHASE_LABELS = {
    (_SRC / "config.py", None),
    (_SRC / "queue.py", "_apply_plan_dispatch"),
    (_SRC / "verbs" / "children.py", "create_child"),
}
_SUFFIX_PATTERNS = ("-ready", "-running", "-done")


def _py_files() -> list[Path]:
    return sorted(_SRC.rglob("*.py"))


class _PhaseLabelsVisitor(ast.NodeVisitor):
    def __init__(self, path: Path) -> None:
        self._path = path
        self._func_stack: list[str | None] = [None]
        self.violations: list[str] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "phase_labels"
            and not _phase_labels_allowed(self._path, self._func_stack[-1])
        ):
            self.violations.append(f"{self._path}:{node.lineno}")
        self.generic_visit(node)


def _violations_state_from_labels(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        if path in _ALLOWED_STATE_FROM_LABELS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "state_from_labels":
                out.append(f"{path}:{node.lineno}")
            if isinstance(node, ast.Attribute) and node.attr == "state_from_labels":
                out.append(f"{path}:{node.lineno}")
    return out


def _violations_exec_records_from_labels(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        if path in _ALLOWED_EXEC_RECORDS_FROM_LABELS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "exec_records_from_labels":
                out.append(f"{path}:{node.lineno}")
            if isinstance(node, ast.Attribute) and node.attr == "exec_records_from_labels":
                out.append(f"{path}:{node.lineno}")
    return out


def _phase_labels_allowed(path: Path, func_name: str | None) -> bool:
    for allowed_path, allowed_func in _ALLOWED_PHASE_LABELS:
        if path != allowed_path:
            continue
        if allowed_func is None or allowed_func == func_name:
            return True
    return False


def _violations_phase_labels(files: list[Path]) -> list[str]:
    out: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _PhaseLabelsVisitor(path)
        visitor.visit(tree)
        out.extend(visitor.violations)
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
    assert _violations_exec_records_from_labels(repo_files) == []
    assert _violations_phase_labels(repo_files) == []
    assert _violations_suffix_reads(repo_files) == []

    sample_dir = tmp_path / "samples"
    sample_dir.mkdir()
    samples = {
        "state.py": textwrap.dedent(
            """
            from issuesmith.projection import state_from_labels
            state_from_labels([], cfg)
            projection.state_from_labels([], cfg)
            """
        ),
        "exec.py": textwrap.dedent(
            """
            from issuesmith.ops.labels import exec_records_from_labels
            exec_records_from_labels(set(), "ns")
            labels.exec_records_from_labels(set(), "ns")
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
        assert len(_violations_state_from_labels(sample_paths)) == 2
        assert len(_violations_exec_records_from_labels(sample_paths)) == 2
        assert len(_violations_phase_labels(sample_paths)) == 1
        assert len(_violations_suffix_reads(sample_paths)) == 1
    finally:
        for path in sample_paths:
            path.unlink(missing_ok=True)
