"""CJK added-line skip for allowlisted external target repos (sumipan/issuesmith#8221)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, reset_config_cache
from issuesmith.gates.worktree import ExternalLeakGate

_CJK_WORD = chr(0x65E5) + chr(0x672C)
_DIARY_REPO = "sumipan/diary"
_PUBLIC_REPO = "sumipan/public"
_HOST_REPO = "sumipan/host"

_ALLOWLIST_CONFIG = {
    "external_leak": {
        "cjk_free_external_targets": True,
        "cjk_allowed_targets": [_DIARY_REPO],
    },
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), capture_output=True, check=True)


def _write_config(tmp_path: Path, monkeypatch, extra: dict | None = None) -> None:
    data: dict = {"repo": _HOST_REPO}
    data.update(extra or {})
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


@pytest.fixture()
def repo(tmp_path: Path):
    """Bare origin cloned on feat; main has ASCII only."""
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


def _body(target_repo: str) -> str:
    return f"```yaml\ntarget_repo: {target_repo}\nbase_branch: main\n```\n\n## Overview\n"


def test_cjk_allowed_target_skips_cjk_check(
    repo: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Allowlisted external target_repo skips CJK added-line violations."""
    _write_config(tmp_path, monkeypatch, _ALLOWLIST_CONFIG)
    _commit(repo, "a.py", "# " + _CJK_WORD + "\n")
    violations = ExternalLeakGate(repo, ["a.py"], "main")._cjk_violations(_body(_DIARY_REPO))
    assert violations == []
    assert "[external_leak] cjk: skipped (reason=cjk_allowed_target)" in capsys.readouterr().err


def test_cjk_check_unchanged_for_other_external_targets(
    repo: Path, tmp_path: Path, monkeypatch,
) -> None:
    """Non-allowlisted external targets still get cjk_added_line violations."""
    _write_config(tmp_path, monkeypatch, _ALLOWLIST_CONFIG)
    _commit(repo, "a.py", "# " + _CJK_WORD + "\n")
    violations = ExternalLeakGate(repo, ["a.py"], "main")._cjk_violations(_body(_PUBLIC_REPO))
    assert any(v.rule_id == "external_leak.cjk_added_line" for v in violations)


@pytest.mark.parametrize(
    "bad_value",
    ["sumipan/diary", [1]],
    ids=["string_scalar", "non_string_element"],
)
def test_cjk_allowed_targets_rejects_non_list(
    tmp_path: Path, monkeypatch, bad_value: object,
) -> None:
    """cjk_allowed_targets must be a list of strings."""
    from issuesmith.config import ConfigError

    _write_config(
        tmp_path,
        monkeypatch,
        {"external_leak": {"cjk_allowed_targets": bad_value}},
    )
    with pytest.raises(ConfigError, match="external_leak.cjk_allowed_targets"):
        get_config()
