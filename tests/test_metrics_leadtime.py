from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.metrics_leadtime import main

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture(autouse=True)
def _config(pytestconfig: pytest.Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "queue": str(tmp_path / "queue.jsonl"),
        "metrics": str(tmp_path / "metrics.jsonl"),
    }
    data["metrics"] = {**(data.get("metrics") or {}), "done_step": "done"}
    data["steps"] = {**(data.get("steps") or {}), "done": {"module": "x.y"}}
    state = {"data": data}

    def write(done_step: str | None = "done") -> None:
        d = state["data"]
        d["metrics"] = {**d["metrics"], "done_step": done_step}
        (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump(d))
        reset_config_cache()

    for name in ("ISSUESMITH_QUEUE_DIR", "METRICS_JSONL_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    write()
    state["write"] = write
    _config.write = write  # type: ignore[attr-defined]
    yield
    reset_config_cache()


def _touch(tmp_path: Path, *, metrics: bool = True, queue: bool = True) -> None:
    if metrics:
        (tmp_path / "metrics.jsonl").write_text("")
    if queue:
        (tmp_path / "queue.jsonl").write_text("")


def _hint_line(err: str) -> bool:
    return any(line.startswith("hint:") for line in err.splitlines())


def test_missing_metrics_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path, metrics=False)
    assert main([]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error[NOT_FOUND]:")
    assert _hint_line(err)


def test_missing_metrics_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path, metrics=False)
    assert main(["--json"]) == 1
    obj = json.loads(capsys.readouterr().out)
    assert list(obj) == ["error"]
    assert obj["error"]["code"] == "NOT_FOUND"
    assert obj["error"]["hint"]


def test_invalid_since(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path)
    assert main(["--since", "2026-13"]) == 2
    assert capsys.readouterr().err.startswith("error[INVALID_VALUE]:")


def test_done_step_unset(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path)
    _config.write(None)  # type: ignore[attr-defined]
    assert main([]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error[CONFIG_ERROR]:")
    assert _hint_line(err)


def test_success_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path)
    assert main(["--json"]) == 0
    obj = json.loads(capsys.readouterr().out)
    assert isinstance(obj, dict)
    assert "error" not in obj


def test_missing_queue(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path, queue=False)
    assert main([]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error[NOT_FOUND]:")
    assert _hint_line(err)
