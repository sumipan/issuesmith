"""MCP read-only server (#9040)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import yaml

from issuesmith.config import reset_config_cache
from issuesmith.mcp import serve
from tests.test_lanes_check import _lanes_cli_env


def _mcp_exchange(messages: list[dict]) -> list[dict]:
    stdin = io.StringIO("\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n")
    stdout = io.StringIO()
    serve(stdin, stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


def _call_tool(name: str, arguments: dict | None = None, *, req_id: int = 2) -> dict:
    responses = _mcp_exchange(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            },
        ]
    )
    return responses[-1]


def test_tools_list_returns_five_read_only_tools():
    """Refs #9040 AC1."""
    responses = _mcp_exchange(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
    )
    init = responses[0]["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert init["serverInfo"]["name"] == "issuesmith"
    tools = responses[1]["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert names == {
        "issuesmith_andon_list",
        "issuesmith_queue_status",
        "issuesmith_lanes_check",
        "issuesmith_metrics_rework",
        "issuesmith_metrics_leadtime",
    }
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools)


def test_queue_status_matches_cli_json(tmp_path: Path, monkeypatch, _issuesmith_config_for_tests):
    """Refs #9040 AC2."""
    from ghdag.forge import LocalForge

    from issuesmith import queue as qmod

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    monkeypatch.setattr(qmod, "get_forge", lambda **_: LocalForge(forge_root))

    response = _call_tool("issuesmith_queue_status")
    mcp_doc = json.loads(response["result"]["content"][0]["text"])
    assert response["result"]["isError"] is False

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert qmod.main(["status", "--json"]) == 0
    cli_doc = json.loads(buf.getvalue())
    assert mcp_doc == cli_doc


def test_unknown_tool_is_jsonrpc_error():
    """Refs #9040 AC3."""
    response = _call_tool("issuesmith_nope")
    assert "result" not in response
    assert response["error"]["code"] == -32602


def test_missing_since_is_jsonrpc_error():
    """Refs #9040 AC4."""
    response = _call_tool("issuesmith_metrics_rework", {})
    assert "result" not in response
    assert response["error"]["code"] == -32602


def test_lanes_check_does_not_enqueue(tmp_path: Path, monkeypatch):
    """Refs #9040 AC5."""
    _lanes_cli_env(tmp_path, monkeypatch)
    from ghdag.forge import get_forge

    from issuesmith.queue_store import QueueStore

    get_forge().issue_create("candidate", "body")
    store = QueueStore()
    before = list(store.snapshot().active_order)

    response = _call_tool("issuesmith_lanes_check")
    assert response["result"]["isError"] is False
    after = list(store.snapshot().active_order)
    assert before == after


def test_tool_failure_returns_is_error_with_error_object(tmp_path: Path, monkeypatch):
    """Refs #9040 AC6."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "org/repo", "timezone": "Asia/Tokyo"}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()

    response = _call_tool("issuesmith_metrics_rework", {"since": "2026-12-01"})
    result = response["result"]
    assert result["isError"] is True
    body = json.loads(result["content"][0]["text"])
    assert body["error"]["code"] == "NOT_FOUND"
