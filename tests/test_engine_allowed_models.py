"""Model allowlist resolution via ghdag project settings (#10384)."""
from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith import engine


@pytest.fixture
def repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(engine, "REPO_ROOT", tmp_path)
    return tmp_path


def test_allowed_models_reads_ghdag_models_yml(repo_root: Path) -> None:
    """AC1: default .ghdag/models.yml engines entry resolves per engine."""
    ghdag_dir = repo_root / ".ghdag"
    ghdag_dir.mkdir()
    (ghdag_dir / "models.yml").write_text(
        "engines:\n  claude: [m-a, m-b]\n",
        encoding="utf-8",
    )
    assert engine._allowed_models("claude") == {"m-a", "m-b"}
    assert engine._allowed_models("codex") is None


def test_allowed_models_follows_models_key_in_ghdag_config(repo_root: Path) -> None:
    """AC2: models key in .ghdag/config.yml selects alternate allowlist file."""
    ghdag_dir = repo_root / ".ghdag"
    ghdag_dir.mkdir()
    (repo_root / "alt").mkdir()
    (repo_root / "alt" / "models.yml").write_text(
        "engines:\n  claude: [m-alt]\n",
        encoding="utf-8",
    )
    (ghdag_dir / "config.yml").write_text(
        "models: alt/models.yml\n",
        encoding="utf-8",
    )
    assert engine._allowed_models("claude") == {"m-alt"}


def test_allowed_models_ignores_legacy_configs_path(repo_root: Path) -> None:
    """AC3: legacy configs/llm-models.yml is not read when .ghdag/ is absent."""
    configs_dir = repo_root / "configs"
    configs_dir.mkdir()
    (configs_dir / "llm-models.yml").write_text(
        "engines:\n  claude: [m-old]\n",
        encoding="utf-8",
    )
    assert engine._allowed_models("claude") is None


def test_light_model_missing_from_ghdag_allowlist_falls_back_to_heavy(
    repo_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC4: disallowed light model falls back to heavy with ghdag allowlist in stderr."""
    ghdag_dir = repo_root / ".ghdag"
    ghdag_dir.mkdir()
    (ghdag_dir / "models.yml").write_text(
        "engines:\n  claude: [m-heavy]\n",
        encoding="utf-8",
    )
    result = engine._apply_light_or_fallback(
        role="design",
        engine="claude",
        heavy_model="m-heavy",
        light_model="m-light",
        source="state",
    )
    assert result == "m-heavy"
    err = capsys.readouterr().err
    assert ".ghdag/models.yml" in err
