"""Develop line packaging and wiring tests."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from string import Template

import pytest
import yaml

from issuesmith.config import load_config, reset_config_cache
from issuesmith.lines import LINES, extract_line
from issuesmith.lines.develop.split import _ALLOWED_TEMPLATE_VARS
from issuesmith.projection import issue_progress
from tests.workflows._develop_host import _PACKAGE_FILES, _REPO_ROOT

_LINE_DEV_DIR = _REPO_ROOT / "src" / "issuesmith" / "lines" / "develop"

_ALLOWED_ISSMITH_IMPORTS = frozenset(
    {
        "issuesmith.cli_errors",
        "issuesmith.contract",
        "issuesmith.verbs",
        "issuesmith.gates",
        "issuesmith.config",
        "issuesmith.andon",
        "issuesmith.forge",
        "issuesmith.merge",
        "issuesmith.diagnose",
        "issuesmith.engine",
        "issuesmith.gates.worktree",
    }
)

_REPAIR_STEP_VARIABLES = frozenset(
    {
        "repair_violations",
        "repair_step_origin",
        "issue_number",
        "worktree_path",
        "branch",
        "base_branch",
        "previous_commits",
    }
)

def test_step_modules_import_only_public_issuesmith_modules() -> None:
    line_dir = _LINE_DEV_DIR
    for path in sorted(line_dir.glob("*.py")):
        if path.name in {"__init__.py", "hooks.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def _ok(name: str) -> bool:
            return any(name == allowed or name.startswith(f"{allowed}.") for allowed in _ALLOWED_ISSMITH_IMPORTS)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("issuesmith."):
                        assert _ok(alias.name), f"{path.name}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("issuesmith."):
                    assert _ok(mod), f"{path.name}: {mod}"
                if mod.startswith("ghdag"):
                    pytest.fail(f"{path.name} must not import ghdag ({mod})")

def test_reference_config_passes_config_show() -> None:
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(_PACKAGE_FILES / "issuesmith.yaml"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "show"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    steps = set(payload.get("steps") or {})
    assert steps == {
        "verify",
        "prepare",
        "review",
        "merge",
        "implement",
        "repair",
        "design",
        "split",
    }

def test_reference_config_repair_step_uses_repair_module() -> None:
    """refs #9456 AC1: reference line repair step uses develop repair module."""
    env = {
        **os.environ,
        "ISSUESMITH_CONFIG": str(_PACKAGE_FILES / "issuesmith.yaml"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "show"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    repair = payload["steps"]["repair"]
    assert repair["module"] == "issuesmith.lines.develop.repair"
    assert repair["template"] == "repair.md"


def test_repair_prompt_uses_only_repair_step_variables() -> None:
    """refs #9456 AC2: repair.md uses only repair step variables and status markers."""
    repair_path = _PACKAGE_FILES / "workflows" / "develop" / "prompts" / "repair.md"
    text = repair_path.read_text(encoding="utf-8")
    variables = set(re.findall(r"\$\{([^}]+)\}", text))
    assert variables <= _REPAIR_STEP_VARIABLES
    assert "REPAIR_DONE" in text
    assert "status: failed" in text
    assert "code: REPAIR" in text
    assert "code: REPAIR_DONE" in text
    assert "workflows/develop/prompts/repair.md" in _EXPECTED_EXTRACT_PATHS

_EXPECTED_EXTRACT_PATHS = frozenset(
    {
        "issuesmith.yaml",
        "workflows/develop/workflow.yml",
        "workflows/develop/templates/prepare.md",
        "workflows/develop/templates/implement.md",
        "workflows/develop/templates/verify.md",
        "workflows/develop/templates/review.md",
        "workflows/develop/templates/merge.md",
        "workflows/develop/prompts/implement.md",
        "workflows/develop/prompts/review.md",
        "workflows/develop/templates/design.md",
        "workflows/develop/prompts/design.md",
        "workflows/develop/prompts/design-recover.md",
        "workflows/develop/prompts/repair.md",
        "workflows/develop/templates/split.md",
        "workflows/develop/prompts/split-child.md",
    }
)

_SPLIT_STEP_TEMPLATE_VARS = frozenset(_ALLOWED_TEMPLATE_VARS)


@pytest.fixture(autouse=True)
def _reset_config_between_tests() -> Iterator[None]:
    reset_config_cache()
    yield
    reset_config_cache()


def test_extracted_reference_line_declares_design_phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #9845: extracted reference line wires design, split, and develop phases."""
    extract_line("develop", tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    cfg = load_config()
    assert [ph.name for ph in cfg.phases] == ["design", "split", "develop"]
    assert cfg.steps["design"].recover_template == "design-recover.md"
    assert cfg.steps["design"].verify == "design_doc"
    assert cfg.split_phase().name == "split"
    assert cfg.implementation_phase().name == "develop"
    assert cfg.closing_phase() is not None
    assert cfg.closing_phase().name == "develop"


def test_design_phase_repos_controls_pass_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #9450 AC2: design phase repos list skips targets outside the list."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    cfg_path = dest / "issuesmith.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    for phase in data["phases"]:
        if phase["name"] == "design":
            phase["repos"] = ["example/reference-host"]
            break
    data["supported_repos"] = ["example/reference-host", "example/other"]
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    cfg = load_config()
    assert cfg.phase_passes_through("design", "example/other") is True
    assert cfg.phase_passes_through("design", "example/reference-host") is False


def test_extracted_reference_line_includes_design_wiring(tmp_path: Path) -> None:
    """refs #9450 AC3: extracted line ships design shell, prompts, and workflow trigger."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    for rel in (
        "workflows/develop/templates/design.md",
        "workflows/develop/prompts/design.md",
        "workflows/develop/prompts/design-recover.md",
    ):
        assert (dest / rel).is_file(), rel
    workflow = yaml.safe_load((dest / "workflows/develop/workflow.yml").read_text(encoding="utf-8"))
    triggers = {entry["label"]: entry["handler"] for entry in workflow["triggers"]}
    assert triggers.get("issuesmith:design-ready") == "design"


def test_extracted_reference_line_includes_split_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #9845: split-ready trigger, dispatch shell, and split-child prompt."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(dest / "issuesmith.yaml"))
    cfg = load_config()
    workflow = yaml.safe_load((dest / "workflows/develop/workflow.yml").read_text(encoding="utf-8"))
    triggers = {entry["label"]: entry["handler"] for entry in workflow["triggers"]}
    assert triggers.get("issuesmith:split-ready") == "split"
    shell = (dest / "workflows/develop/templates/split.md").read_text(encoding="utf-8")
    assert "dispatch split" in shell
    assert 'handler_name=split' in shell
    assert cfg.steps["split"].template == "split-child.md"
    assert (dest / "workflows/develop/prompts/split-child.md").is_file()


def test_split_child_prompt_uses_only_step_variables() -> None:
    """refs #9845: split-child.md template variables match the split step."""
    prompt_path = _PACKAGE_FILES / "workflows" / "develop" / "prompts" / "split-child.md"
    identifiers = set(Template(prompt_path.read_text(encoding="utf-8")).get_identifiers())
    assert identifiers <= _SPLIT_STEP_TEMPLATE_VARS
    assert "child_body_file" in identifiers


def test_extracted_reference_line_queue_next_phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """refs #9845: queue picks develop, split, or none from milestone labels."""
    extract_line("develop", tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    cfg = load_config()
    design_done = cfg.phase_labels("design")[2]
    milestone = cfg.milestone_label
    split_done = cfg.phase_labels("split")[2]
    assert issue_progress([design_done], None, cfg).next_phase() == "develop"
    assert issue_progress([design_done, milestone], None, cfg).next_phase() == "split"
    assert issue_progress([design_done, milestone, split_done], None, cfg).next_phase() is None


def test_extracted_line_workflow_resolves_templates(tmp_path: Path) -> None:
    """Refs #9239 AC2."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    cfg_data = yaml.safe_load((dest / "issuesmith.yaml").read_text(encoding="utf-8"))
    workflow_rel = cfg_data["paths"]["workflow"]
    workflow_path = dest / workflow_rel
    assert workflow_path.is_file(), workflow_rel
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    template_dir_rel = workflow.get("template_dir") or ""
    template_root = workflow_path.parent / template_dir_rel
    templates: set[str] = set()
    handlers = workflow.get("handlers") or {}
    for handler in handlers.values():
        if not isinstance(handler, dict):
            continue
        for step in handler.get("steps") or []:
            if isinstance(step, dict):
                name = step.get("template")
                if isinstance(name, str) and name.strip():
                    templates.add(name.strip())
    for template in templates:
        assert (template_root / f"{template}.md").is_file(), template


@pytest.fixture(scope="module")
def built_wheel_site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the wheel once (offline, no build isolation) and install it to a target dir."""
    tmp_path = tmp_path_factory.mktemp("wheel")
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(_REPO_ROOT),
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(wheel_dir),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    wheels = sorted(wheel_dir.glob("issuesmith-*.whl"))
    assert len(wheels) == 1, wheels
    install_root = tmp_path / "site"
    install_root.mkdir()
    ins = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            str(wheels[0]),
            "--no-deps",
            "--target",
            str(install_root),
        ],
        capture_output=True,
        text=True,
    )
    assert ins.returncode == 0, ins.stderr
    return install_root

def test_built_wheel_imports_reference_line_modules(tmp_path: Path, built_wheel_site: Path) -> None:
    """refs #7197 AC1: wheel install exposes packaged develop-line modules."""
    install_root = built_wheel_site
    install_str = str(install_root.resolve())
    script = textwrap.dedent(
        f"""\
        import issuesmith
        from pathlib import Path
        root = Path({install_str!r}).resolve()
        pkg = Path(issuesmith.__file__).resolve()
        assert str(root) in str(pkg), (root, pkg)
        from issuesmith.lines.develop import hooks, implement, merge, prepare, review, verify
        assert hasattr(hooks, "DevelopLineHooks")
        """
    )
    (tmp_path / "outside").mkdir()
    probe = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path / "outside",
        env={**os.environ, "PYTHONPATH": str(install_root)},
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr + probe.stdout

def test_built_wheel_extract_line_writes_all_files(tmp_path: Path, built_wheel_site: Path) -> None:
    """refs #7197 AC2: extract-line from wheel writes all packaged wiring files."""
    install_root = built_wheel_site
    dest = tmp_path / "extracted"
    (tmp_path / "cwd").mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "extract-line", "develop", str(dest)],
        cwd=tmp_path / "cwd",
        env={**os.environ, "PYTHONPATH": str(install_root)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    paths = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    assert paths == _EXPECTED_EXTRACT_PATHS
    for rel in _EXPECTED_EXTRACT_PATHS:
        assert (dest / rel).is_file(), rel

def test_extract_line_refuses_existing_file(tmp_path: Path) -> None:
    """refs #7197 AC7: extract-line refuses to overwrite existing wiring."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    before = (dest / "issuesmith.yaml").read_text(encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "issuesmith", "config", "extract-line", "develop", str(dest)],
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1, proc.stderr
    assert "error[CONFLICT]" in proc.stderr
    assert (dest / "issuesmith.yaml").read_text(encoding="utf-8") == before
    file_count = sum(1 for path in dest.rglob("*") if path.is_file())
    assert file_count == len(_EXPECTED_EXTRACT_PATHS)

def test_extract_line_rejects_unknown_line(tmp_path: Path) -> None:
    """refs #7197 AC8: unknown line name is INVALID_VALUE with develop hint."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "issuesmith",
            "config",
            "extract-line",
            "nosuch",
            str(tmp_path / "out"),
        ],
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2, proc.stderr
    assert "error[INVALID_VALUE]" in proc.stderr
    assert f"lines: {', '.join(LINES)}" in proc.stderr

def test_repository_has_no_legacy_workflows_develop_tree() -> None:
    """refs #7197 AC10: reference line wiring is not duplicated under workflows/develop."""
    assert not (_REPO_ROOT / "workflows" / "develop").exists()
