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


def test_queue_reset_is_unknown_command_with_hint(capsys):
    err = run_error(capsys, ["queue", "reset"], "UNKNOWN_COMMAND")
    hint = next(l for l in err.splitlines() if l.startswith("hint: "))
    assert "queue unblock" in hint and "labels reset" in hint


@pytest.fixture
def pr_diff_step(monkeypatch):
    from types import SimpleNamespace

    tier = SimpleNamespace(kind="pr_diff", light_max_diff_lines=200)
    cfg = SimpleNamespace(steps={"review": SimpleNamespace(tier=tier)})
    monkeypatch.setattr("issuesmith.step_tier.get_config", lambda: cfg)


BASE_ARGS = ["--diff-lines", "10", "--unchecked-ac", "0"]


def test_tier_pr_diff_with_gates_pass(capsys, pr_diff_step):
    from issuesmith.step_tier import main as tier_main

    assert tier_main("review", BASE_ARGS + ["--gates-pass", "true"]) == 0
    assert capsys.readouterr().out.strip() == "light"


@pytest.mark.parametrize("flag", [["--p2-all-pass", "true"], ["--p2-all-pass=true"]])
def test_tier_pr_diff_removed_flag_reports_unknown_argument(capsys, pr_diff_step, flag):
    from issuesmith.step_tier import main as tier_main

    assert tier_main("review", BASE_ARGS + flag) == ERROR_EXIT["UNKNOWN_ARGUMENT"]
    err = capsys.readouterr().err
    assert err.startswith("error[UNKNOWN_ARGUMENT]: ") and "Traceback" not in err
    hint = next(l for l in err.splitlines() if l.startswith("hint: "))
    assert "--gates-pass" in hint


def test_tier_pr_diff_missing_gates_pass(capsys, pr_diff_step):
    from issuesmith.step_tier import main as tier_main

    with pytest.raises(SystemExit) as exc:
        tier_main("review", BASE_ARGS)
    assert exc.value.code == ERROR_EXIT["MISSING_ARGUMENT"]
    assert capsys.readouterr().err.startswith("error[MISSING_ARGUMENT]: ")


def test_deps_without_subcommand_reports_missing_argument(capsys):
    err = run_error(capsys, ["deps"], "MISSING_ARGUMENT")
    hint = err.split("hint: ", 1)[1]
    assert "check" in hint


def test_deps_help_prints_help_and_exits_zero(capsys):
    try:
        code = main(["deps", "--help"])
    except SystemExit as exc:
        code = exc.code
    assert code in (0, None)
    captured = capsys.readouterr()
    assert "check" in captured.out and "error[" not in captured.err


def test_tier_pr_diff_json_prints_step_and_tier(capsys, pr_diff_step):
    import json

    from issuesmith.step_tier import main as tier_main

    assert tier_main("review", BASE_ARGS + ["--gates-pass", "true", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"step_id": "review", "tier": "light"}


def test_tier_design_doc_json_and_bare_word(capsys, tmp_path):
    import json

    body = tmp_path / "b.md"
    body.write_text("plain text", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["tier", "design", "--body-file", str(body)])
    assert capsys.readouterr().out.strip() == "light"
    with pytest.raises(SystemExit):
        main(["tier", "design", "--body-file", str(body), "--json"])
    assert json.loads(capsys.readouterr().out) == {"step_id": "design", "tier": "light"}


def test_json_argument_error_is_json_on_stdout(capsys):
    assert pytest.raises(SystemExit, main, ["deps", "check", "abc", "--json"]).value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    import json

    assert set(json.loads(captured.out)["error"]) == {"code", "message", "hint"}


def test_same_argument_error_without_json_stays_text(capsys):
    run_error(capsys, ["deps", "check", "abc"], "INVALID_VALUE")


def test_parser_without_json_errors_keeps_text(capsys):
    assert pytest.raises(SystemExit, main, ["tick", "--all", "--json"]).value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error[UNKNOWN_ARGUMENT]")
