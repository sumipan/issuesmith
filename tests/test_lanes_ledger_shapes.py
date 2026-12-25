from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

from issuesmith import engine
from issuesmith.config import ConfigError, get_config, reset_config_cache
from issuesmith.lanes import load_ledger

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


def _load(tmp_path: Path, data: dict):
    p = tmp_path / "ledger.yml"
    p.write_text(yaml.safe_dump(data))
    return load_ledger(p)


@pytest.mark.parametrize("value", [[1], [], ""])
def test_workflows_not_mapping(tmp_path: Path, value: object) -> None:
    with pytest.raises(ConfigError) as ei:
        _load(tmp_path, {"workflows": value})
    assert "workflows" in str(ei.value)
    assert ei.value.hint


@pytest.mark.parametrize(
    ("items", "path"),
    [(["12x", 3.5, 7], "workflows.other[0]"), ([7, 3.5], "workflows.other[1]"),
     ([True], "workflows.other[0]")],
)
def test_bad_items(tmp_path: Path, items: list, path: str) -> None:
    with pytest.raises(ConfigError) as ei:
        _load(tmp_path, {"workflows": {"other": items}})
    assert path in str(ei.value)


def test_workflow_value_not_list(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as ei:
        _load(tmp_path, {"workflows": {"other": 5}})
    assert "workflows.other" in str(ei.value)
    assert "5" in ei.value.hint


def test_non_string_workflow_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as ei:
        _load(tmp_path, {"workflows": {1: [2]}})
    assert "workflows" in str(ei.value)
    assert "1" in ei.value.hint


def test_high_labels_not_list(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as ei:
        _load(tmp_path, {"high_labels": "urgent"})
    assert "high_labels" in str(ei.value)
    assert "urgent" in ei.value.hint


def test_valid_values(tmp_path: Path) -> None:
    assert _load(tmp_path, {"workflows": {"other": ["12", 9, 9, 0]}}).workflows == {
        "other": [12, 9]
    }
    assert _load(tmp_path, {"workflows": {"other": None}}).workflows == {}
    assert _load(tmp_path, {"workflows": None}).workflows == {}
    assert _load(tmp_path, {}).workflows == {}
    assert _load(tmp_path, {"high_labels": None}).high_labels == ()
    assert _load(tmp_path, {}).high_labels == ()
    assert _load(tmp_path, {"high_labels": ["urgent"]}).high_labels == ("urgent",)


def test_old_state_hint_is_parseable(
    pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "engine_state": str(tmp_path / "state" / "engine.yml"),
    }
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    try:
        (get_config().root / engine._OLD_STATE_FILE_NAME).write_text("{}\n")
        with pytest.raises(ConfigError) as ei:
            engine._reject_old_state_file()
        match = re.search(r"issuesmith engine switch [^\n]*", ei.value.hint or "")
        assert match
        role, spec = next(iter(get_config().engines.items()))
        engine_name, model = spec.heavy[0]
        cmd = match.group(0).replace("<role>", role).replace("<engine>", engine_name)
        assert "[--model M]" in cmd
        cmd = cmd.replace("[--model M]", f"--model {model}")
        argv = shlex.split(cmd)[2:]
        args = engine._build_parser().parse_args(argv)
        assert args.model == model
    finally:
        (get_config().root / engine._OLD_STATE_FILE_NAME).unlink(missing_ok=True)
        reset_config_cache()
