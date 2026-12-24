import io
import sys

import pytest

from issuesmith.cli import main
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import reset_config_cache


@pytest.fixture(autouse=True)
def bundled_config(pytestconfig, monkeypatch):
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"))
    reset_config_cache()
    yield
    reset_config_cache()
def run_error(capsys, argv, code):
    assert pytest.raises(SystemExit, main, argv).value.code == ERROR_EXIT[code]
    err = capsys.readouterr().err
    assert err.startswith(f"error[{code}]: ") and "\nhint: " in err and "Traceback" not in err
    return err
def test_dispatch_without_step_id_reports_missing_argument(capsys):
    run_error(capsys, ["dispatch"], "MISSING_ARGUMENT")
@pytest.mark.parametrize("stdin", ["not json", "", "[]"])
def test_comments_with_bad_stdin_reports_invalid_value(capsys, monkeypatch, stdin):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    run_error(capsys, ["comments"], "INVALID_VALUE")
def test_tier_with_missing_body_file_reports_not_found(capsys, tmp_path):
    run_error(capsys, ["tier", "design", "--body-file", str(tmp_path / "missing.md")], "NOT_FOUND")
def test_tier_with_unreadable_body_file_reports_failed(capsys, tmp_path):
    run_error(capsys, ["tier", "design", "--body-file", str(tmp_path)], "FAILED")
def test_issue_create_foreign_repo_reports_invalid_value(capsys):
    err = run_error(capsys, ["gh", "issue", "create", "--repo", "other/repo", "--title", "t", "--body", "b"], "INVALID_VALUE")
    assert "example/reference-host" in err and "CLAUDE.md" not in err
