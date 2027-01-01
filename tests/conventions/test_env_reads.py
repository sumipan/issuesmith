"""Every ``os.environ`` / ``os.getenv`` use lives in ``env.py`` or an allow-listed function."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from pathlib import Path

import pytest

from issuesmith import config, engine, env

PKG = Path(env.__file__).resolve().parent

ALLOWED: dict[tuple[str, str], str] = {
    ("engine.py", "_engine_child_env"): "builds the LLM child environment with child_env(os.environ, ...)",
    ("ops/publish.py", "continue_rebase_past_changelog"): "copy for a child process",
    ("target_checks.py", "_key_command_digest"): "copy for a child process",
    ("target_checks.py", "_run_setup_command"): "copy for a child process",
    ("gates/command.py", "run_command"): "copy for a child process",
}


def find_reads(source: str) -> list[tuple[int, str]]:
    """Return ``(line, enclosing function)`` for each environment access."""
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in ("environ", "getenv")
        ):
            found.append((node.lineno, func))
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            if any(a.name in ("environ", "getenv") for a in node.names):
                found.append((node.lineno, func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return found


def violations(module: str, source: str) -> list[str]:
    if module == "env.py":
        return []
    return [
        f"{module}:{line} in {func}"
        for line, func in find_reads(source)
        if (module, func) not in ALLOWED
    ]


def test_no_unlisted_environment_reads():
    bad: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        bad += violations(rel, path.read_text(encoding="utf-8"))
    assert not bad, "environment access outside issuesmith.env: " + "; ".join(bad)


def test_checker_reports_new_read():
    src = "import os\n\ndef sneaky():\n    return os.environ.get('X')\n"
    assert violations("engine.py", src) == ["engine.py:4 in sneaky"]
    assert violations("env.py", src) == []
    assert violations("engine.py", "from os import getenv\n") == ["engine.py:1 in <module>"]


def test_allow_list_entries_still_match():
    for module, func in ALLOWED:
        found = find_reads((PKG / module).read_text(encoding="utf-8"))
        assert any(f == func for _, f in found), (module, func)


def readme_env_names(text: str) -> set[str]:
    lines = text.splitlines()
    start = lines.index("### Environment variables")
    names: set[str] = set()
    seen_table = False
    for line in lines[start + 1 :]:
        if line.startswith("|"):
            seen_table = True
            m = re.match(r"\|\s*`([^`]+)`", line)
            if m:
                names.add(m.group(1))
        elif seen_table and not line.strip():
            break
    return names


def test_readme_table_matches_env_vars(pytestconfig: pytest.Config):
    text = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    assert readme_env_names(text) == {v.name for v in env.ENV_VARS}


def _table(names: list[str]) -> str:
    rows = "\n".join(f"| `{n}` | x | y |" for n in names)
    return f"### Environment variables\n\n| Name | Default | Meaning |\n|---|---|---|\n{rows}\n\nafter\n"


def test_readme_parser_detects_one_sided_differences():
    expected = {v.name for v in env.ENV_VARS}
    names = sorted(expected)
    assert readme_env_names(_table(names)) == expected
    assert readme_env_names(_table([*names, "EXTRA_VAR"])) != expected
    assert readme_env_names(_table(names[1:])) != expected


def test_constants_agree():
    assert env.CALLER_STEP == "ISSUESMITH_CALLER_STEP"
    assert config._CONFIG_ENV == env.CONFIG
    import ghdag.dag as dag

    assert env.REDO_ATTEMPT == dag.ENV_ATTEMPT
    assert env.REDO_REASON_PATH == dag.ENV_REASON_PATH
    assert env.REDO_PREVIOUS_RESULT == dag.ENV_PREVIOUS_RESULT


_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9]*(_[A-Z0-9]+)+$")


def env_name_constants(namespace: Mapping[str, object]) -> set[str]:
    """Values of upper-case entries that look like environment variable names."""
    return {
        v
        for k, v in namespace.items()
        if k.isupper() and isinstance(v, str) and _ENV_NAME.match(v)
    }


def test_env_name_constants_are_listed():
    unlisted = env_name_constants(vars(env)) - {v.name for v in env.ENV_VARS}
    assert unlisted == set(), f"name constants in env.py without an ENV_VARS entry: {sorted(unlisted)}"


def test_env_constant_check_reports_unlisted_name():
    listed = {v.name for v in env.ENV_VARS}
    found = env_name_constants({**vars(env), "NEW_ONE": "ISSUESMITH_NEW_ONE"})
    assert "ISSUESMITH_NEW_ONE" in found - listed
    ignored = env_name_constants({**vars(env), "lower": "ISSUESMITH_LOWER", "PLAIN": "x"})
    assert ignored - listed == set()
