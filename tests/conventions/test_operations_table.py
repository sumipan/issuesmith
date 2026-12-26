import importlib
from pathlib import Path

import pytest

import issuesmith.cli
from issuesmith.config import reset_config_cache
from issuesmith.operations import OPERATIONS, mcp_operations

_BUNDLED = Path(__file__).resolve().parents[2] / "src/issuesmith/lines/develop/files/issuesmith.yaml"

PLACEHOLDER_REASONS = ("undecided", "read-only; no MCP tool yet")


@pytest.fixture(autouse=True)
def _config(monkeypatch, tmp_path):
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(_BUNDLED.read_text())
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


def _resolve_handler(handler: str):
    module_name, _, attr = handler.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def test_operations_rows_are_the_cli_leaf_commands():
    commands = [op.command for op in OPERATIONS]
    assert len(commands) == len(set(commands)), "duplicate rows"
    leaves = issuesmith.cli.leaf_commands()
    assert set(commands) == leaves, (
        f"missing rows: {sorted(leaves - set(commands))!r}; "
        f"rows that are not leaves: {sorted(set(commands) - leaves)!r}"
    )


def test_operations_mcp_fields_complete():
    for op in OPERATIONS:
        if op.mcp_tool is None:
            assert op.reason.strip(), f"{op.name}: reason required when mcp_tool is None"
            assert op.reason not in PLACEHOLDER_REASONS, f"{op.name}: placeholder reason"
        else:
            assert op.mcp_description, f"{op.name}: mcp_description required"
            assert op.mcp_handler, f"{op.name}: mcp_handler required"
            assert callable(_resolve_handler(op.mcp_handler)), f"{op.name}: mcp_handler not callable"


def test_description_prefix_matches_changes_state():
    for op in mcp_operations():
        prefix = "Changes state: " if op.mcp_changes_state else "Read-only: "
        assert op.mcp_description.startswith(prefix), op.mcp_tool


def test_operations_module_has_no_placeholder_text():
    text = Path(importlib.import_module("issuesmith.operations").__file__).read_text(encoding="utf-8")
    assert "undecided" not in text
    assert "no MCP tool yet" not in text


def test_mcp_operations_sorted_and_exposed():
    exposed = [op for op in OPERATIONS if op.mcp_tool is not None]
    listed = list(mcp_operations())
    assert listed == sorted(exposed, key=lambda o: o.mcp_tool or "")
