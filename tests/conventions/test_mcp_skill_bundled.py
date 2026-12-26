import fnmatch
import re
import tomllib
from pathlib import Path

import pytest

import issuesmith.cli
import issuesmith.mcp
from issuesmith.config import reset_config_cache
from issuesmith.operations import mcp_operations

ROOT = Path(__file__).resolve().parents[2]
_BUNDLED = ROOT / "src/issuesmith/lines/develop/files/issuesmith.yaml"

SKILLS = ("file-issue", "operate-line", "report-line")
SKILL_DIR = ROOT / "src" / "issuesmith" / "skills"

TOOLS_NOT_IN_SKILLS: dict[str, str] = {
    "issuesmith_comments": "Reads Issue comments; no skill step needs them.",
    "issuesmith_config_schema": "Describes the config schema; the skills read the live config instead.",
    "issuesmith_tier": "Classifies a change for a step inside the line; no skill step uses it.",
    "issuesmith_rehearse_check_steps": "Rehearses check steps for line authors; not part of operating the line.",
    "issuesmith_preexisting_failures": "Used by the line inside verify; no skill step uses it.",
    "issuesmith_deps_check": "Checks Issue dependencies for the line; no skill step needs it.",
    "issuesmith_queue_audit": "Audits queue history for maintainers; no skill step uses it.",
    "issuesmith_labels_reconcile": "Repairs labels after manual edits; a person decides when to run it.",
}


@pytest.fixture(autouse=True)
def _config(monkeypatch, tmp_path):
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(_BUNDLED.read_text())
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


def _texts() -> dict[str, str]:
    return {n: (SKILL_DIR / n / "SKILL.md").read_text(encoding="utf-8") for n in SKILLS}


def _tools() -> set[str]:
    return {op.mcp_tool for op in mcp_operations() if op.mcp_tool}


def _used(skill_texts: dict[str, str]) -> set[str]:
    return {m for t in skill_texts.values() for m in re.findall(r"issuesmith_[a-z_]+", t)}


def unknown_tools(skill_texts: dict[str, str], tools: set[str]) -> list[str]:
    return sorted(_used(skill_texts) - tools)


def unused_tools(skill_texts: dict[str, str], tools: set[str], excluded: dict[str, str]) -> list[str]:
    used = _used(skill_texts)
    problems = {t for t in tools - used if not excluded.get(t, "").strip()}
    problems |= {t for t in excluded if t in used or t not in tools}
    return sorted(problems)


def skills_missing_from(text: str, skills) -> list[str]:
    return sorted(s for s in skills if s not in text)


_COMMAND = re.compile(r"(?:^|[`])issuesmith ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?", re.MULTILINE)


def unknown_commands(skill_texts: dict[str, str], leaves: set[tuple[str, ...]]) -> list[str]:
    firsts = {leaf[0] for leaf in leaves}
    bad = set()
    for text in skill_texts.values():
        for m in _COMMAND.finditer(text):
            a, b = m.group(1), m.group(2)
            if (a,) in leaves:
                continue
            if b is not None and (a, b) in leaves:
                continue
            if a in firsts and b is None:
                bad.add(f"issuesmith {a}")
                continue
            bad.add(f"issuesmith {a} {b}" if b else f"issuesmith {a}")
    return sorted(bad)


def deployment_specific(skill_texts: dict[str, str]) -> list[str]:
    bad = []
    for name, text in skill_texts.items():
        for line in text.splitlines():
            if any(s in line for s in ("/home/", "/Users/", "/work/", "/tmp/")) or re.search(r"[^\x00-\x7f]", _strip_punct(line)):
                bad.append(f"{name}: {line}")
    return sorted(bad)


def _strip_punct(line: str) -> str:
    return re.sub(r"[\u2010-\u2027\u2190-\u21ff\u2026]", "", line)


def test_skills_are_bundled_in_one_place():
    for n in SKILLS:
        assert (SKILL_DIR / n / "SKILL.md").is_file()
    assert not (ROOT / "skills").exists()
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    globs = data["tool"]["setuptools"]["package-data"]["issuesmith"]
    for n in SKILLS:
        assert any(fnmatch.fnmatch(f"skills/{n}/SKILL.md", g) for g in globs), n


def test_skills_name_only_existing_tools():
    assert unknown_tools(_texts(), _tools()) == []


def test_every_tool_is_in_a_skill_or_excluded():
    assert unused_tools(_texts(), _tools(), TOOLS_NOT_IN_SKILLS) == []


def test_instructions_name_every_skill():
    assert skills_missing_from(issuesmith.mcp._INSTRUCTIONS, SKILLS) == []
    assert "issuesmith/skills/" in issuesmith.mcp._INSTRUCTIONS


def test_readme_and_llms_link_bundled_skills():
    for f in ("README.md", "llms.txt"):
        text = (ROOT / f).read_text(encoding="utf-8")
        for n in SKILLS:
            assert f"src/issuesmith/skills/{n}/SKILL.md" in text, (f, n)


def test_skills_name_only_existing_commands():
    assert unknown_commands(_texts(), issuesmith.cli.leaf_commands()) == []


def test_skills_have_no_deployment_specific_text():
    assert deployment_specific(_texts()) == []
    assert not any("{draft|sub|develop}" in t for t in _texts().values())


def test_failure_cases_on_synthetic_input():
    assert unknown_tools({"a": "use issuesmith_nope"}, {"issuesmith_queue_status"}) == ["issuesmith_nope"]
    assert unused_tools({"a": ""}, {"issuesmith_x"}, {}) == ["issuesmith_x"]
    assert unused_tools({"a": ""}, {"issuesmith_x"}, {"issuesmith_x": ""}) == ["issuesmith_x"]
    assert skills_missing_from("file-issue and operate-line", SKILLS) == ["report-line"]
    assert unknown_commands({"a": "issuesmith queue nope"}, {("queue", "status")}) == ["issuesmith queue nope"]
