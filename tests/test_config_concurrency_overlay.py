"""``paths.concurrency`` overlay file: merge rules and rejected content."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith.config import ConfigError, load_config

_BASE: dict[str, Any] = {
    "repo": "o/a",
    "supported_repos": ["o/a", "o/b"],
    "phases": [
        {"name": "p", "role": "implementation", "entry_step": "implement", "handler": "develop"}
    ],
}


def _load(tmp_path: Path, overlay_text: str | None, concurrency: dict[str, Any] | None = None):
    data = dict(_BASE)
    if concurrency is not None:
        data["concurrency"] = concurrency
    if overlay_text is not None:
        (tmp_path / "overlay.yaml").write_text(overlay_text, encoding="utf-8")
        data["paths"] = {"concurrency": "overlay.yaml"}
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(cfg_path)


_BASE_CONCURRENCY = {
    "default": 2,
    "per_engine": {"claude": 3, "codex": 4},
    "max_dispatch_per_tick": 5,
}


def test_overlay_overrides_only_keys_present_in_file(tmp_path: Path) -> None:
    cfg = _load(tmp_path, "default: 7\n", _BASE_CONCURRENCY)
    assert cfg.concurrency.default == 7
    assert dict(cfg.concurrency.per_engine) == {"claude": 3, "codex": 4}
    assert cfg.concurrency.max_dispatch_per_tick == 5


def test_overlay_per_engine_is_merged_into_yaml_mapping(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        "per_engine: {codex: 9, gemini: 1}\nmax_dispatch_per_tick: 2\n",
        _BASE_CONCURRENCY,
    )
    assert dict(cfg.concurrency.per_engine) == {"claude": 3, "codex": 9, "gemini": 1}
    assert cfg.concurrency.default == 2
    assert cfg.concurrency.max_dispatch_per_tick == 2


def test_overlay_without_yaml_concurrency_section_applies(tmp_path: Path) -> None:
    cfg = _load(tmp_path, "default: 4\nper_engine: {claude: 2}\n")
    assert cfg.concurrency.default == 4
    assert dict(cfg.concurrency.per_engine) == {"claude": 2}


@pytest.mark.parametrize("text", ["", "# only a comment\n", "null\n"])
def test_empty_overlay_changes_nothing(tmp_path: Path, text: str) -> None:
    cfg = _load(tmp_path, text, _BASE_CONCURRENCY)
    assert cfg.concurrency.default == 2
    assert dict(cfg.concurrency.per_engine) == {"claude": 3, "codex": 4}
    assert cfg.concurrency.max_dispatch_per_tick == 5


def test_missing_overlay_file_is_ignored(tmp_path: Path) -> None:
    data = dict(_BASE, paths={"concurrency": "absent.yaml"}, concurrency={"default": 3})
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert load_config(cfg_path).concurrency.default == 3


@pytest.mark.parametrize(
    "text",
    [
        "- default\n- 3\n",
        "just a string\n",
        "default: 3\nbogus: 1\n",
        "default: three\n",
        "default: true\n",
        "default: 1.5\n",
        "max_dispatch_per_tick: '2'\n",
        "max_dispatch_per_tick: false\n",
        "per_engine: [claude, 2]\n",
        "per_engine: {claude: many}\n",
        "per_engine: {claude: true}\n",
        "default: [unclosed\n",
    ],
    ids=[
        "list_top_level",
        "scalar_top_level",
        "unknown_key",
        "default_string",
        "default_bool",
        "default_float",
        "max_dispatch_string",
        "max_dispatch_bool",
        "per_engine_list",
        "per_engine_value_string",
        "per_engine_value_bool",
        "invalid_yaml",
    ],
)
def test_invalid_overlay_is_rejected_naming_paths_concurrency(
    tmp_path: Path, text: str
) -> None:
    with pytest.raises(ConfigError) as info:
        _load(tmp_path, text, _BASE_CONCURRENCY)
    assert "paths.concurrency" in info.value.message


def test_overlay_unknown_key_has_unknown_key_code(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        _load(tmp_path, "bogus: 1\n")
    assert info.value.code == "CONFIG_UNKNOWN_KEY"
    assert "paths.concurrency" in info.value.message
    assert "bogus" in info.value.message


def test_non_mapping_per_engine_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        _load(tmp_path, None, {"per_engine": 5})
    assert "concurrency.per_engine" in info.value.message
    assert "mapping" in (info.value.hint or "")
