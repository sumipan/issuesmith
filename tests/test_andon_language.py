"""Andon GitHub text comes from the language pack (nexus #4471)."""
from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock, patch

import pytest
import yaml

from issuesmith.language import EN, LanguagePack

_CUSTOM_MESSAGES = {
    "andon.answered": "lantern {andon_id} got reply {action}",
    "andon.widen_failed": "no metadata block; wanted {files}",
}


def _write_pack(path, messages: dict[str, str]) -> None:
    data = {}
    for f in dataclasses.fields(LanguagePack):
        value = getattr(EN, f.name)
        if isinstance(value, tuple):
            value = list(value)
        elif not isinstance(value, str):
            value = dict(value)
        data[f.name] = value
    data["messages"] = {**data["messages"], **messages}
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Return a factory for a LocalForge client, optionally with a custom pack."""
    from ghdag.forge import get_forge

    from issuesmith.config import reset_config_cache

    def _make(*, custom_pack: bool):
        payload: dict = {"repo": "example/repo"}
        if custom_pack:
            _write_pack(tmp_path / "pack.yaml", _CUSTOM_MESSAGES)
            payload["language_pack"] = "pack.yaml"
        cfg_path = tmp_path / "issuesmith.yaml"
        cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
        monkeypatch.setenv("GHDAG_FORGE", "local")
        monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
        reset_config_cache()
        return get_forge()

    yield _make
    reset_config_cache()


def _widen_failed_comment(issue_body: str) -> str:
    from issuesmith.andon import _handle_widen_action

    client = MagicMock()
    client.issue_get.return_value = {"body": issue_body}
    with patch("issuesmith.andon.resume") as mock_resume:
        _handle_widen_action(client, 7, "p1", ["src/new.py"])
    mock_resume.assert_not_called()
    client.issue_comment.assert_called_once()
    issue, body = client.issue_comment.call_args[0]
    assert issue == 7
    return body


def test_widen_failed_comment_is_english_with_default_pack(make_client):
    make_client(custom_pack=False)
    body = _widen_failed_comment("no yaml here")
    assert body.startswith("<!-- andon-widen-failed -->\n")
    assert "Cannot widen allow_paths" in body
    assert "src/new.py" in body


def test_widen_failed_comment_uses_custom_pack(make_client):
    make_client(custom_pack=True)
    body = _widen_failed_comment("no yaml here")
    assert body.startswith("<!-- andon-widen-failed -->\n")
    assert "no metadata block; wanted ['src/new.py']" in body
    assert "Cannot widen" not in body


def test_repeated_line_uses_language_pack(tmp_path, monkeypatch):
    """Refs #10321 AC-10."""
    from unittest.mock import patch

    from ghdag.forge import get_forge

    from issuesmith.andon import Andon, answer, raise_andon
    from issuesmith.config import reset_config_cache

    custom_line = "CUSTOM after {action} try {recommended}"
    _write_pack(
        tmp_path / "pack.yaml",
        {
            **_CUSTOM_MESSAGES,
            "andon.repeated_previous": custom_line,
        },
    )

    wf_path = tmp_path / "workflow.yml"
    wf_path.write_text(
        yaml.safe_dump(
            {
                "handlers": {
                    "impl": {
                        "steps": [
                            {"id": "p0"},
                            {"id": "p1", "depends": "p0"},
                            {"id": "p3", "depends": "p1"},
                            {"id": "cp2", "depends": ["p1", "p3"]},
                            {"id": "m1", "depends": ["cp2", "p3"]},
                        ],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/repo",
                "language_pack": "pack.yaml",
                "paths": {"workflow": str(wf_path)},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    reset_config_cache()
    client = get_forge()

    number = client.issue_create("lang", "body")
    first = Andon(
        id=f"wf:{number}:m1:0",
        kind="blocked",
        issue=number,
        step="m1",
        summary="one",
        rule_id="merge.pr_checks_failed",
        facts={"failed_step": "m1", "rule_ids": ["merge.pr_checks_failed"]},
    )
    raise_andon(client, first, metrics_path=tmp_path / "m.jsonl")
    with patch("issuesmith.andon._call_resume_hook"):
        answer(client, first.id, "resume_from_m1", metrics_path=tmp_path / "m.jsonl")
    second = Andon(
        id=first.id,
        kind="blocked",
        issue=number,
        step="m1",
        summary="two",
        rule_id="merge.pr_checks_failed",
        facts={"failed_step": "m1", "rule_ids": ["merge.pr_checks_failed"]},
    )
    raise_andon(client, second, metrics_path=tmp_path / "m.jsonl")
    bodies = [str(c.get("body") or "") for c in client.get_issue_comments(number)]
    line = next(b.splitlines()[0] for b in reversed(bodies) if "```andon" in b)
    assert line == "CUSTOM after resume_from_m1 try resume_from_cp2"
