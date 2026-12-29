"""andon answer/note on an unknown id: coded error, no traceback."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.andon import AndonNotFoundError, ResumeBlockedError, answer, note
from issuesmith.cli import main
from issuesmith.config import reset_config_cache
from issuesmith.errors import IssuesmithError

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"


@pytest.fixture
def env(tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load((_REPO_ROOT / BUNDLED).read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
        }
    )
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    yield tmp_path
    reset_config_cache()


def test_cli_answer_unknown_id(env, capsys):
    with pytest.raises(SystemExit) as info:
        main(["andon", "answer", "nope", "resume", "--by", "human"])
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert "error[NOT_FOUND]" in err
    assert any(
        line.startswith("hint:") and "andon list" in line for line in err.splitlines()
    )
    assert "Traceback" not in err


def _check(exc):
    assert isinstance(exc, IssuesmithError)
    assert isinstance(exc, KeyError)
    assert isinstance(exc, AndonNotFoundError)
    assert exc.code == "NOT_FOUND"
    assert str(exc) == "Andon not found: nope"


def test_library_answer_unknown_id(env):
    from ghdag.forge import get_forge

    with pytest.raises(AndonNotFoundError) as info:
        answer(get_forge(), "nope", "resume")
    _check(info.value)


def test_library_note_unknown_id(env):
    from ghdag.forge import get_forge

    with pytest.raises(AndonNotFoundError) as info:
        note(get_forge(), "nope", "k", "v")
    _check(info.value)


def test_resume_blocked_error_is_issuesmith_error():
    exc = ResumeBlockedError("msg")
    assert isinstance(exc, IssuesmithError)
    assert isinstance(exc, ValueError)
    assert exc.code == "FAILED"
    assert exc.hint == "answer with one of the options above"
    assert str(exc) == "msg"


def test_answered_action_message():
    exc = AndonNotFoundError("a:1:s:0", answered_action="resume")
    assert exc.code == "NOT_FOUND"
    assert exc.answered_action == "resume"
    assert str(exc) == "Andon already answered: a:1:s:0 (answer: resume)"
    assert AndonNotFoundError("x").answered_action is None
