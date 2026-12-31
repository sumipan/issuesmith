import io
import json

from issuesmith.mcp import serve
from issuesmith.cli import config_schema_payload
from issuesmith.operations import OPERATIONS, mcp_operations
from issuesmith.schemas import SCHEMA_NAMES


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
        assert tool["annotations"] == {"readOnlyHint": not op.mcp_changes_state}
        prefix = "Changes state: " if op.mcp_changes_state else "Read-only: "
        assert tool["description"].startswith(prefix)
        props = tool["inputSchema"].get("properties", {})
        required = tool["inputSchema"].get("required", [])
        assert set(required) == set(op.mcp_required_args)
        assert set(props) == set(op.mcp_required_args) | set(op.mcp_optional_args)
        assert tool["inputSchema"]["additionalProperties"] is False


VALID_ARGS = {
    "since": "2026-01-01",
    "issue": 1,
    "step_id": "design",
    "parent": 1,
    "phase": "develop",
    "source": "mcp-test",
    "priority": "normal",
    "requested_by": "tester",
    "request_id": "r1",
    "reason": "because",
    "andon_id": "issuesmith:1:review:0",
    "action": "approve",
}

NEW_TOOLS = {
    "issuesmith_queue_doctor",
    "issuesmith_engine_show",
    "issuesmith_engine_check",
    "issuesmith_milestone_status",
    "issuesmith_config_show",
    "issuesmith_config_schema",
    "issuesmith_queue_audit",
    "issuesmith_queue_enqueue",
    "issuesmith_queue_dequeue",
    "issuesmith_queue_release",
    "issuesmith_queue_unblock",
    "issuesmith_andon_answer",
    "issuesmith_andon_diagnose",
    "issuesmith_labels_reconcile",
    "issuesmith_resume",
    "issuesmith_milestone_resume",
}
READ_ONLY_NEW = NEW_TOOLS & {
    "issuesmith_queue_doctor",
    "issuesmith_engine_show",
    "issuesmith_engine_check",
    "issuesmith_milestone_status",
    "issuesmith_config_show",
    "issuesmith_config_schema",
}


def _list_tools():
    out = io.StringIO()
    serve(io.StringIO(_rpc("tools/list")), out)
    return json.loads(out.getvalue())["result"]["tools"]


def test_tools_list_has_new_tools_and_none_for_rows_without_one():
    names = {t["name"] for t in _list_tools()}
    assert NEW_TOOLS <= names
    assert len(names) == 26
    assert "issuesmith_lanes_check" not in names
    without = [op for op in OPERATIONS if op.mcp_tool is None]
    assert without and not any(op.mcp_handler for op in without)


def test_read_only_hint_per_tool():
    tools = {t["name"]: t for t in _list_tools()}
    state_changing = NEW_TOOLS - READ_ONLY_NEW
    assert len(state_changing) == 10
    for name, tool in tools.items():
        expected = name not in state_changing
        assert tool["annotations"] == {"readOnlyHint": expected}, name
        assert tool["description"].startswith("Read-only: " if expected else "Changes state: ")
    assert sum(t["annotations"]["readOnlyHint"] for t in tools.values()) == 16


def test_tools_call_missing_required_arg_returns_invalid_params():
    for op in mcp_operations():
        for index, arg in enumerate(op.mcp_required_args):
            earlier = {a: VALID_ARGS[a] for a in op.mcp_required_args[:index]}
            out = io.StringIO()
            serve(
                io.StringIO(_rpc("tools/call", {"name": op.mcp_tool, "arguments": earlier})),
                out,
            )
            body = json.loads(out.getvalue())
            assert body["error"]["code"] == -32602, (op.mcp_tool, arg)
            assert body["error"]["message"] == f"Invalid params: {arg} is required"


def test_tools_call_unknown_argument_returns_invalid_params():
    for tool, extra in (
        ("issuesmith_queue_status", "bogus"),
        ("issuesmith_resume", "force"),
        ("issuesmith_resume", "rebuild"),
        ("issuesmith_queue_enqueue", "force"),
    ):
        op = next(o for o in mcp_operations() if o.mcp_tool == tool)
        arguments = {a: VALID_ARGS[a] for a in op.mcp_required_args}
        arguments[extra] = True
        out = io.StringIO()
        serve(io.StringIO(_rpc("tools/call", {"name": tool, "arguments": arguments})), out)
        body = json.loads(out.getvalue())
        assert body["error"]["code"] == -32602
        assert body["error"]["message"] == f"Invalid params: unknown argument {extra}"


def _call_config_schema(arguments: dict) -> dict:
    out = io.StringIO()
    params = {"name": "issuesmith_config_schema", "arguments": arguments}
    serve(io.StringIO(_rpc("tools/call", params)), out)
    return json.loads(out.getvalue())["result"]


def test_config_schema_tool_has_only_optional_name():
    op = next(o for o in mcp_operations() if o.mcp_tool == "issuesmith_config_schema")
    assert op.mcp_required_args == ()
    assert op.mcp_optional_args == ("name",)
    tool = next(t for t in _list_tools() if t["name"] == "issuesmith_config_schema")
    assert tool["inputSchema"]["properties"]["name"]["enum"] == list(SCHEMA_NAMES)


def test_config_schema_tool_matches_command_with_and_without_name():
    result = _call_config_schema({})
    assert not result.get("isError")
    assert json.loads(result["content"][0]["text"]) == config_schema_payload()
    for name in SCHEMA_NAMES:
        result = _call_config_schema({"name": name})
        assert json.loads(result["content"][0]["text"]) == config_schema_payload(name)


def test_config_schema_tool_unknown_name_is_a_tool_error():
    result = _call_config_schema({"name": "no-such-schema"})
    assert result.get("isError") or "error" in result
