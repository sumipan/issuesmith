"""Reference develop line requires_chain doctor checks (refs #8768)."""

from __future__ import annotations

from pathlib import Path

from issuesmith.config import load_config, reset_config_cache
from issuesmith.lines import extract_line
from issuesmith.ops.doctor import requires_chain_report


def test_extracted_reference_line_passes_requires_chain(
    tmp_path: Path, monkeypatch
) -> None:
    """refs #8768 AC-1: extracted develop config passes requires_chain validation."""
    dest = tmp_path / "host"
    extract_line("develop", dest)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(dest / "issuesmith.yaml"))
    reset_config_cache()
    report = requires_chain_report(load_config().steps)
    assert report == "requires_chain: ok"
