import importlib

import issuesmith.cli
from issuesmith.operations import OPERATIONS, mcp_operations


def _resolve_handler(handler: str):
    module_name, _, attr = handler.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def test_operations_cover_cli_handlers():
    table_tops = {op.command[0] for op in OPERATIONS}
    handler_keys = set(issuesmith.cli._HANDLERS)
    missing = sorted(handler_keys - table_tops)
    unknown = sorted(table_tops - handler_keys)
    assert table_tops == handler_keys, (
        f"missing commands in OPERATIONS: {missing!r}; unknown commands: {unknown!r}"
    )


def test_operations_mcp_fields_complete():
    for op in OPERATIONS:
        if op.mcp_tool is None:
            assert op.reason, f"{op.name}: reason required when mcp_tool is None"
        else:
            assert op.mcp_description, f"{op.name}: mcp_description required"
            assert op.mcp_handler, f"{op.name}: mcp_handler required"
            assert callable(_resolve_handler(op.mcp_handler)), f"{op.name}: mcp_handler not callable"


def test_mcp_operations_sorted_and_exposed():
    exposed = [op for op in OPERATIONS if op.mcp_tool is not None]
    listed = list(mcp_operations())
    assert listed == sorted(exposed, key=lambda o: o.mcp_tool or "")