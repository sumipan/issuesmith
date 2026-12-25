import io
import json
import sys

import pytest

from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT


def run(monkeypatch, stream):
    monkeypatch.setattr(sys, "stdin", stream)
    return pytest.raises(SystemExit, main, ["comments"]).value.code


@pytest.mark.parametrize(
    "stdin",
    [
        '{"comments":[{}]}',
        '{"comments":5}',
        '{"comments":["x"]}',
        '{"comments":[{"body":1}]}',
        io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="utf-8"),
    ],
)
def test_bad_stdin_reports_invalid_value(capsys, monkeypatch, stdin):
    if isinstance(stdin, str):
        stdin = io.StringIO(stdin)
    assert run(monkeypatch, stdin) == ERROR_EXIT["INVALID_VALUE"]
    err = capsys.readouterr().err
    assert err.startswith("error[INVALID_VALUE]: ")
    assert "\nhint: " in err
    assert "Traceback" not in err


def test_bad_item_message_has_index(capsys, monkeypatch):
    run(monkeypatch, io.StringIO('{"comments":[{}]}'))
    assert "comments[0]" in capsys.readouterr().err


def test_mixed_list_keeps_user_comments(capsys, monkeypatch):
    data = {
        "body": "b",
        "comments": [{"body": "user says"}, {"body": "## B1 plan"}, {"body": "PIPELINE_STATUS: x"}],
    }
    with pytest.raises(SystemExit) as exc:
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(data)))
        main(["comments"])
    assert exc.value.code in (0, None)
    expected = json.dumps({"body": "b", "comments": [{"body": "user says"}]}, indent=2, ensure_ascii=False) + "\n"
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize("stdin", ['{"body":"b"}', '{"body":"b","comments":null}'])
def test_missing_or_null_comments_gives_empty_list(capsys, monkeypatch, stdin):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit):
        main(["comments"])
    assert capsys.readouterr().out == '{\n  "body": "b",\n  "comments": []\n}\n'
