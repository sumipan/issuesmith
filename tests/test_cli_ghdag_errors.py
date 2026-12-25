import json

import pytest

from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT, fail
from issuesmith.config import reset_config_cache
from issuesmith.errors import InvalidValueError


@pytest.fixture(autouse=True)
def bundled_config(pytestconfig, monkeypatch):
    import os

    for key in [k for k in os.environ if k.startswith("ISSUESMITH_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"))
    reset_config_cache()
    yield
    reset_config_cache()


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def test_andon_list_without_token_prints_error_line(capsys, no_token):
    with pytest.raises(SystemExit) as info:
        main(["andon", "list"])
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("error[") and "GITHUB_TOKEN" in err and "Traceback" not in err


def test_andon_list_json_without_token_prints_error_object(capsys, no_token):
    with pytest.raises(SystemExit) as info:
        main(["andon", "list", "--json"])
    assert info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert list(payload) == ["error"]
    assert set(payload["error"]) == {"code", "message", "hint"}


def test_issuesmith_error_output_unchanged(capsys, monkeypatch):
    def boom(*a, **k):
        raise InvalidValueError("bad value", hint="fix it")

    monkeypatch.setattr("ghdag.forge.get_forge", boom)
    with pytest.raises(SystemExit) as info:
        main(["andon", "list"])
    assert info.value.code == ERROR_EXIT["INVALID_VALUE"] == 2
    assert capsys.readouterr().err == "error[INVALID_VALUE]: bad value\nhint: fix it\n"


def test_fail_unknown_code_returns_one(capsys):
    assert fail("NOT_A_REAL_CODE", "m") == 1
    assert capsys.readouterr().err.startswith("error[NOT_A_REAL_CODE]: m")
    assert fail("NOT_A_REAL_CODE", "m", output_json=True) == 1
