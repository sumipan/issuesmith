from __future__ import annotations

import yaml

from issuesmith import config as config_module
from issuesmith.config import load_config
from issuesmith.lines import extract_line
from issuesmith import metrics_leadtime


def test_extracted_line_metrics_leadtime_runs_on_empty_records(tmp_path, monkeypatch, capsys):
    extract_line("develop", tmp_path)
    (tmp_path / "jobs").mkdir(exist_ok=True)
    (tmp_path / "jobs" / "metrics.jsonl").write_text("")
    (tmp_path / "jobs" / "issuesmith-queue.jsonl").write_text("")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    config_module.reset_config_cache()
    try:
        rc = metrics_leadtime.main(["--since", "2026-01-01", "--json"])
    finally:
        config_module.reset_config_cache()
    assert rc == 0
    assert "done_step" not in capsys.readouterr().err


def test_extracted_done_step_is_last_develop_workflow_step(tmp_path):
    extract_line("develop", tmp_path)
    cfg = load_config(tmp_path / "issuesmith.yaml")
    wf = yaml.safe_load((tmp_path / "workflows/develop/workflow.yml").read_text())
    last = wf["handlers"]["develop"]["steps"][-1]["id"]
    assert cfg.metrics.done_step == last
    develop = next(p for p in cfg.phases if p.name == "develop")
    assert develop.steps[-1] == last
