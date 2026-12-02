"""Partial engine state files: absent roles fall back to config heavy-route defaults."""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith import engine

_TEST_HEAVY_ROUTES = {
    "design": (
        ("claude", "m1"),
        ("codex", "m2"),
        ("cursor", "m3"),
    ),
    "implementation": (
        ("claude", "m4"),
        ("cursor", "m5"),
    ),
}
_TEST_ROLE_ENGINES = {
    role: tuple(eng for eng, _ in routes)
    for role, routes in _TEST_HEAVY_ROUTES.items()
}
_TEST_LIGHT_ROUTES = {role: None for role in _TEST_HEAVY_ROUTES}


def _patch_engine_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "ROLE_ENGINES", _TEST_ROLE_ENGINES)
    monkeypatch.setattr(engine, "HEAVY_ROUTES", _TEST_HEAVY_ROUTES)
    monkeypatch.setattr(engine, "LIGHT_ROUTES", _TEST_LIGHT_ROUTES)


def test_load_state_fills_absent_role_from_heavy_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1 sumipan/nexus#8513 — absent roles use the first heavy-route engine/model."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_file = repo / ".pipeline-state" / "issuesmith-engine.yml"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        "implementation:\n  engine: cursor\n  model: pinned\n",
        encoding="utf-8",
    )

    _patch_engine_routes(monkeypatch)
    monkeypatch.setattr(engine, "REPO_ROOT", repo)
    monkeypatch.setattr(engine, "STATE_FILE", state_file)
    monkeypatch.setattr(engine, "LEGACY_STATE_FILE", repo / ".issuesmith-engine")
    monkeypatch.setattr(engine, "_engine_state_path_explicit", lambda: False)

    state = engine.load_state()
    assert state["implementation"] == {"engine": "cursor", "model": "pinned"}
    assert state["design"] == {"engine": "claude", "model": "m1"}


def test_build_role_route_skips_paused_head_of_absent_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-2 sumipan/nexus#8513 — design route skips a paused default head engine."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_file = repo / ".pipeline-state" / "issuesmith-engine.yml"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        "implementation:\n  engine: cursor\n  model: pinned\n",
        encoding="utf-8",
    )

    _patch_engine_routes(monkeypatch)
    monkeypatch.setattr(engine, "REPO_ROOT", repo)
    monkeypatch.setattr(engine, "STATE_FILE", state_file)
    monkeypatch.setattr(engine, "LEGACY_STATE_FILE", repo / ".issuesmith-engine")
    monkeypatch.setattr(engine, "_engine_state_path_explicit", lambda: False)

    pairs = engine._build_role_route(
        "design",
        engine.RoleSelection(engine="claude", model="m1"),
        None,
        {"claude"},
    )
    assert pairs == [("codex", "m2"), ("cursor", "m3")]


def test_load_state_rejects_non_mapping_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-3 sumipan/nexus#8513 — null role entries remain invalid."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_file = repo / ".pipeline-state" / "issuesmith-engine.yml"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        "design: null\n"
        "implementation:\n  engine: cursor\n  model: pinned\n",
        encoding="utf-8",
    )

    _patch_engine_routes(monkeypatch)
    monkeypatch.setattr(engine, "REPO_ROOT", repo)
    monkeypatch.setattr(engine, "STATE_FILE", state_file)
    monkeypatch.setattr(engine, "LEGACY_STATE_FILE", repo / ".issuesmith-engine")
    monkeypatch.setattr(engine, "_engine_state_path_explicit", lambda: False)

    with pytest.raises(ValueError, match="missing role configuration: design"):
        engine.load_state()
