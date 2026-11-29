"""external_leak gate: secrets only; helpers (sumipan/issuesmith#8234)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, load_config, reset_config_cache
from issuesmith.gates.worktree import (
    ExternalLeakGate,
    external_target_state,
    is_external_target,
    line_has_cjk,
)

_CJK_WORD = chr(0x65E5) + chr(0x672C)
_FAKE_GHP = "ghp_" + "a" * 36
_FULLWIDTH_PAREN = chr(0xFF08)
_HANGUL = chr(0xD55C)
_BACKSLASH = chr(0x5C)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), capture_output=True, check=True)


def _write_config(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "sumipan/host"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


@pytest.fixture()
def repo(tmp_path: Path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "test@test.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "keep.py").write_text("x = 1\n", encoding="utf-8")
    _git(origin, "add", "keep.py")
    _git(origin, "commit", "-m", "init")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], capture_output=True, check=True)
    _git(clone, "config", "user.email", "test@test.com")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "checkout", "-b", "feat")
    return clone


def _commit(repo_path: Path, name: str, text: str) -> None:
    (repo_path / name).write_text(text, encoding="utf-8")
    _git(repo_path, "add", name)
    _git(repo_path, "commit", "-m", f"add {name}")


_EXTERNAL_BODY = "```yaml\ntarget_repo: sumipan/other\nbase_branch: main\n```\n\n## Overview\n"
_NO_TARGET_BODY = "```yaml\nbase_branch: main\n```\n\n## Overview\n"


def test_gate_ignores_added_cjk_on_external_target(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Added CJK lines must not produce external_leak violations (#8234)."""
    _write_config(tmp_path, monkeypatch)
    _commit(repo, "a.py", "# " + _CJK_WORD + "\n")
    violations = ExternalLeakGate(repo, ["a.py"], "main").check(_EXTERNAL_BODY, [])
    assert violations == []


def test_gate_reports_secret_pattern_on_external_target(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Secret patterns in changed files still fail the external_leak gate."""
    _write_config(tmp_path, monkeypatch)
    _commit(repo, "leak.py", "TOKEN = '" + _FAKE_GHP + "'\n")
    violations = ExternalLeakGate(repo, ["leak.py"], "main").check(_EXTERNAL_BODY, [])
    assert len(violations) == 1
    assert violations[0].rule_id == "external_leak.secret_pattern"


def test_gate_has_no_target_unknown_for_body_without_target_repo(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Issue body without target_repo must not fail when CJK is added."""
    _write_config(tmp_path, monkeypatch)
    _commit(repo, "a.py", "# " + _CJK_WORD + "\n")
    violations = ExternalLeakGate(repo, ["a.py"], "main").check(_NO_TARGET_BODY, [])
    assert violations == []


def test_config_rejects_external_leak_section(tmp_path: Path, monkeypatch) -> None:
    """Top-level external_leak: is no longer valid issuesmith.yaml."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {"repo": "example/app", "external_leak": {"cjk_free_external_targets": True}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="external_leak") as excinfo:
        load_config(cfg_path)
    assert excinfo.value.code == "CONFIG_UNKNOWN_KEY"


def test_is_external_target_compares_with_host_repo(tmp_path: Path, monkeypatch) -> None:
    _write_config(tmp_path, monkeypatch)
    assert is_external_target("```yaml\ntarget_repo: sumipan/other\n```\n")
    assert not is_external_target("```yaml\ntarget_repo: sumipan/host\n```\n")
    assert external_target_state("") == "unknown"
    assert external_target_state("```yaml\nbase_branch: main\n```\n") == "unknown"


def test_line_has_cjk_literal_fullwidth_and_hangul() -> None:
    assert line_has_cjk("x = 1  # " + _CJK_WORD)
    assert line_has_cjk("see " + _FULLWIDTH_PAREN)
    assert line_has_cjk(_HANGUL)


def test_line_has_cjk_decodes_unicode_escapes() -> None:
    assert line_has_cjk("s = '" + _BACKSLASH + "u65e5'")
    assert line_has_cjk("s = '" + _BACKSLASH + "U0000672C'")


def test_line_has_cjk_accepts_ascii_and_latin_escapes() -> None:
    assert not line_has_cjk("plain ascii (#3909)")
    assert not line_has_cjk("s = '" + _BACKSLASH + "u00e9'")
    assert not line_has_cjk("")


def test_no_external_leak_symbols_in_src() -> None:
    """Config and gate must not keep removed external_leak YAML keys."""
    import issuesmith.config as config_mod
    from issuesmith.gates import worktree as wt

    src = (
        Path(config_mod.__file__).read_text(encoding="utf-8")
        + Path(wt.__file__).read_text(encoding="utf-8")
    )
    for needle in (
        "cjk_added_line",
        "cjk_free_external_targets",
        "cjk_allowed_targets",
        "ExternalLeakConfig",
    ):
        assert needle not in src
