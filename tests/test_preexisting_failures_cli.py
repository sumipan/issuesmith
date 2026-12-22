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
