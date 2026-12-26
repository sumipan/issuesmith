import io
import json

from issuesmith.mcp import serve
from issuesmith.operations import mcp_operations


def _rpc(method: str, params: dict | None = None, msg_id: int = 1) -> str:
    message: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message) + "\n"


def test_tools_list_matches_operations_table():
    out = io.StringIO()
    serve(io.StringIO(_rpc("tools/list")), out)
    tools = json.loads(out.getvalue())["result"]["tools"]
    expected_names = [op.mcp_tool for op in mcp_operations()]
    assert [t["name"] for t in tools] == expected_names
    by_name = {t["name"]: t for t in tools}
    for op in mcp_operations():
        tool = by_name[op.mcp_tool]
        assert tool["description"] == op.mcp_description
        assert tool["annotations"] == {"readOnlyHint": True}
        props = tool["inputSchema"].get("properties", {})
        required = tool["inputSchema"].get("required", [])
        assert set(required) == set(op.mcp_required_args)
        assert set(props) == set(op.mcp_required_args) | set(op.mcp_optional_args)
        assert tool["inputSchema"]["additionalProperties"] is False


def test_tools_call_missing_required_arg_returns_invalid_params():
    for op in mcp_operations():
        if not op.mcp_required_args:
            continue
        for arg in op.mcp_required_args:
            out = io.StringIO()
            serve(
                io.StringIO(
                    _rpc(
                        "tools/call",
                        {"name": op.mcp_tool, "arguments": {}},
                        msg_id=1,
                    )
                ),
                out,
            )
            body = json.loads(out.getvalue())
            assert body["error"]["code"] == -32602
            assert body["error"]["message"] == f"Invalid params: {arg} is required"