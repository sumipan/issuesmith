"""Commands that README.md, llms.txt and error hints tell a user to run exist."""

from __future__ import annotations

import ast
import contextlib
import io
from pathlib import Path
import re
import subprocess
import sys

import pytest

# Import first: modules that bind get_config at import time must not capture a patch.
import issuesmith.github_api  # noqa: F401
import issuesmith.observe.main_health  # noqa: F401
import issuesmith.ops.dispatch  # noqa: F401

from issuesmith.cli import _HANDLERS, leaf_commands, main
from issuesmith.config import reset_config_cache
from issuesmith.operations import OPERATIONS

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "issuesmith"
_BUNDLED = PKG / "lines/develop/files/issuesmith.yaml"

_START = re.compile(r"(?:(?<=^)|(?<=[\s$(|;&]))(?:python3 -m )?issuesmith ")
_WORD = re.compile(r"^[a-z][a-z0-9-]*$")
_QUOTED = re.compile(r"""([`'"])(.+?)\1""")
_GROUP = re.compile(r"\{([^{}]*)\}")

Entry = tuple[str, int, tuple[str, ...]]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(_BUNDLED.read_text())
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    for var in ("ISSUESMITH_READ_ONLY", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    _HELP_CACHE.clear()
    yield
    reset_config_cache()


def _words_in(text: str) -> list[tuple[str, ...]]:
    found: list[tuple[str, ...]] = []
    for m in _START.finditer(text):
        words: list[str] = []
        for raw in text[m.end():].split():
            word = raw.rstrip(",.;:)")
            if not _WORD.match(word):
                break
            words.append(word)
            if word != raw:
                break
        if words:
            found.append(tuple(words))
    return found


def collect_markdown(text: str, path: str) -> list[Entry]:
    entries: list[Entry] = []
    in_fence = False
    for no, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        spans = [line] if in_fence else line.split("`")[1::2]
        for span in spans:
            for words in _words_in(span):
                entries.append((path, no, words))
    return entries


def _resolve(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            else:
                parts.append("<X>")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _resolve(node.left), _resolve(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _hint_text(text: str) -> str:
    spans = [m.group(2) for m in _QUOTED.finditer(text) if "issuesmith" in m.group(2)]
    return "\n".join(spans) if spans else text


def collect_hints(source: str, path: str) -> list[Entry]:
    exprs: list[ast.expr] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            exprs.extend(k.value for k in node.keywords if k.arg == "hint")
            if isinstance(node.func, ast.Name) and node.func.id == "fail" and len(node.args) >= 3:
                exprs.append(node.args[2])
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and "hint" in t.id.lower() for t in targets):
                exprs.append(node.value)
    entries: list[Entry] = []
    for expr in exprs:
        text = _resolve(expr)
        if text is None:
            continue
        for words in _words_in(_hint_text(text)):
            entries.append((path, expr.lineno, words))
    return entries


_HELP_CACHE: dict[tuple[str, ...], str] = {}


def _run_help(prefix: tuple[str, ...]) -> tuple[object, str]:
    buf = io.StringIO()
    code: object = "no-exit"
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        try:
            main([*prefix, "--help"])
        except SystemExit as exc:
            code = exc.code
    return code, buf.getvalue()


def _subcommands(prefix: tuple[str, ...]) -> set[str]:
    if prefix not in _HELP_CACHE:
        _HELP_CACHE[prefix] = _run_help(prefix)[1]
    usage = _HELP_CACHE[prefix].split("\n\n", 1)[0]
    usage = " ".join(usage.split())
    names: set[str] = set()
    m = _GROUP.search(usage)
    if m:
        names.update(n.strip() for n in m.group(1).split(",") if n.strip())
    n = len(prefix)
    for op in OPERATIONS:
        if len(op.command) > n and op.command[:n] == prefix:
            names.add(op.command[n])
    return names


def check(words: tuple[str, ...]) -> str | None:
    """Return an error description, or None when the command exists."""
    if words[0] not in _HANDLERS:
        return f"unknown command {words[0]!r}"
    if words[0] == "gh":
        return None
    prefix: tuple[str, ...] = (words[0],)
    for word in words[1:]:
        known = _subcommands(prefix)
        if not known:
            break
        if word not in known:
            return (
                f"unknown subcommand {word!r} of {' '.join(prefix)!r} "
                f"(known: {', '.join(sorted(known))})"
            )
        prefix = (*prefix, word)
    code, _ = _run_help(prefix)
    if code != 0:
        return f"'{' '.join(prefix)} --help' exited with {code!r}"
    return None


def problems(entries: list[Entry]) -> list[str]:
    out = []
    for path, no, words in entries:
        err = check(words)
        if err:
            out.append(f"{path}:{no}: issuesmith {' '.join(words)}: {err}")
    return out


def _repo_entries() -> dict[str, list[Entry]]:
    result: dict[str, list[Entry]] = {}
    for name in ("README.md", "llms.txt"):
        result[name] = collect_markdown((ROOT / name).read_text(encoding="utf-8"), name)
    hints: list[Entry] = []
    for py in sorted(PKG.rglob("*.py")):
        rel = str(py.relative_to(ROOT))
        hints.extend(collect_hints(py.read_text(encoding="utf-8"), rel))
    result["hints"] = hints
    return result


def test_repository_commands_are_registered():
    found = _repo_entries()
    for key, entries in found.items():
        assert entries, f"no commands collected from {key}"
    all_entries = [e for entries in found.values() for e in entries]
    assert problems(all_entries) == []


def test_fenced_block_unknown_command():
    text = "intro\n```\nissuesmith nosuchcmd\n```\n"
    entries = collect_markdown(text, "S.md")
    assert entries == [("S.md", 3, ("nosuchcmd",))]
    (msg,) = problems(entries)
    assert msg.startswith("S.md:3:") and "nosuchcmd" in msg


def test_inline_unknown_subcommand():
    text = "Run `python3 -m issuesmith queue nosuchsub` now\n"
    (msg,) = problems(collect_markdown(text, "S.md"))
    assert "S.md:1:" in msg and "'nosuchsub' of 'queue'" in msg


def test_prose_between_code_spans_is_not_read():
    text = "see `a` issuesmith frobnicate `b`\n"
    assert collect_markdown(text, "S.md") == []


@pytest.mark.parametrize(
    "source",
    [
        'fail("X", "m", hint="run issuesmith nosuchcmd")',
        "fail(\"X\", \"m\", \"run 'issuesmith nosuchcmd'\")",
        '_FOO_HINT = f"run issuesmith nosuchcmd {x}"',
        'X_HINT = "run " + "issuesmith nosuchcmd"',
    ],
)
def test_hint_unknown_command(source):
    (msg,) = problems(collect_hints("\n" + source + "\n", "s.py"))
    assert msg.startswith("s.py:2:") and "nosuchcmd" in msg


def test_hint_only_quoted_span_is_read():
    src = (
        'x = f(hint="check that the issuesmith config are readable, '
        "then rerun 'issuesmith queue doctor'\")\n"
    )
    entries = collect_hints(src, "s.py")
    assert [e[2] for e in entries] == [("queue", "doctor")]
    assert problems(entries) == []


def test_positionals_are_not_subcommands(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("must not be called")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    text = (
        "```\nissuesmith config extract-line develop .\n"
        "issuesmith tier foo\nissuesmith gh issue view 1\n```\n"
    )
    entries = collect_markdown(text, "S.md")
    assert [e[2] for e in entries] == [
        ("config", "extract-line", "develop"),
        ("tier", "foo"),
        ("gh", "issue", "view"),
    ]
    assert problems(entries) == []


def test_no_command_in_placeholders():
    text = 'issuesmith <command>\nissuesmith --help\npip install "issuesmith[ghdag]"\n'
    assert collect_markdown("```\n" + text + "```\n", "S.md") == []
    assert collect_markdown("`issuesmith <command>` `issuesmith --help`", "S.md") == []


README_COMMAND_TABLES = ("## CLI Reference", "### `engine` subcommands", "### `queue` subcommands")

_INTERNAL = "internal dispatch helper, described in prose under `engine` subcommands"
UNDOCUMENTED_COMMANDS: dict[tuple[str, ...], str] = {
    ("engine", "run"): _INTERNAL,
    ("engine", "exec"): _INTERNAL,
    ("engine", "resolve"): _INTERNAL,
}


def readme_command_rows(text: str) -> set[tuple[str, ...]]:
    """Commands named in the first cell of the README command tables."""
    lines = text.splitlines()
    found: set[tuple[str, ...]] = set()
    for heading in README_COMMAND_TABLES:
        if heading not in lines:
            continue
        seen_table = False
        for line in lines[lines.index(heading) + 1 :]:
            if line.startswith("|"):
                seen_table = True
                cells = re.split(r"(?<!\\)\|", line)
                if len(cells) < 2:
                    continue
                for span in cells[1].split("`")[1::2]:
                    words: list[str] = []
                    for word in span.split():
                        if not _WORD.match(word):
                            break
                        words.append(word)
                    if words:
                        found.add(tuple(words))
            elif seen_table and not line.strip():
                break
    return found


def test_every_leaf_command_has_a_readme_row(pytestconfig: pytest.Config):
    text = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    missing = leaf_commands() - readme_command_rows(text) - UNDOCUMENTED_COMMANDS.keys()
    assert not missing, f"commands without a README row: {sorted(' '.join(c) for c in missing)}"


def test_undocumented_commands_exist():
    stale = sorted(" ".join(c) for c in UNDOCUMENTED_COMMANDS if c not in leaf_commands())
    assert not stale, f"UNDOCUMENTED_COMMANDS entries that are not commands: {stale}"
    assert all(UNDOCUMENTED_COMMANDS.values())


def test_readme_command_parser_detects_missing_row():
    def sample(rows: str) -> str:
        return (
            "## CLI Reference\n\n| Command | Purpose |\n|---|---|\n"
            f"{rows}\nprose `issuesmith e`\n\n"
            "### Other\n\n| Command | Purpose |\n|---|---|\n| `z y` | x |\n"
        )

    rows = "| `a b` / `a c` | x |\n| `d (--x \\| --y)` / `f g` | y |\n"
    assert readme_command_rows(sample(rows)) == {("a", "b"), ("a", "c"), ("d",), ("f", "g")}
    assert readme_command_rows(sample("| `a b` / `a c` | x |\n")) == {("a", "b"), ("a", "c")}
