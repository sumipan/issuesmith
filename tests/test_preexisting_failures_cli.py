import io
import json
import shutil
import pytest
from issuesmith.cli import main
from issuesmith.config import get_config, reset_config_cache
from issuesmith.mcp import serve
from issuesmith.preexisting_failures import record_path
def test_cli_json_matches_mcp_tool_in_read_only_mode(pytestconfig, tmp_path, monkeypatch, capsys):
    config = tmp_path / "issuesmith.yaml"
    shutil.copy(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml", config)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(config))
    monkeypatch.setenv("ISSUESMITH_READ_ONLY", "1")
    reset_config_cache()
    path = record_path(get_config())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"test_id": "old"}\n{"test_id": "new"}\n', encoding="utf-8")
    assert pytest.raises(SystemExit, main, ["preexisting-failures", "list", "--json"]).value.code == 0
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "issuesmith_preexisting_failures"}}
    out = io.StringIO()
    serve(io.StringIO(json.dumps(request) + "\n"), out)
    reset_config_cache()
    mcp_text = json.loads(out.getvalue())["result"]["content"][0]["text"]
    assert json.loads(capsys.readouterr().out) == json.loads(mcp_text) == [{"test_id": "new"}, {"test_id": "old"}]


def test_base_failure_test_ids_needs_every_id_recorded_on_the_same_base():
    from issuesmith.preexisting_failures import base_failure_test_ids

    sha = "a" * 40
    rows = [
        {"target_repo": "o/r", "base_branch": "main", "test_id": "t1", "base_commit": sha},
        {"target_repo": "o/r", "base_branch": "main", "test_id": "t2", "base_commit": sha.upper()},
        {"target_repo": "o/r", "base_branch": "dev", "test_id": "t3", "base_commit": sha},
    ]
    kw = dict(target_repo="o/r", base_branch="main", base_commit=sha)
    assert base_failure_test_ids(rows, test_ids=["t2", "t1"], **kw) == ["t1", "t2"]
    assert base_failure_test_ids(rows, test_ids=["t1", "new"], **kw) == []
    assert base_failure_test_ids(rows, test_ids=["t3"], **kw) == []
    assert base_failure_test_ids(rows, test_ids=[], **kw) == []
    assert base_failure_test_ids(rows, test_ids=["t1"], **{**kw, "base_commit": "b" * 40}) == []
    assert base_failure_test_ids(rows, test_ids=["t1"], **{**kw, "target_repo": "o/x"}) == []
