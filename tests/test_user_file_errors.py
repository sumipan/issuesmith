"""CLI: unreadable user files end in a coded error with a hint, never a traceback."""

from __future__ import annotations

import json

import pytest
import yaml

from issuesmith.cli import main
from issuesmith.config import reset_config_cache

BAD = b"\xff\xfe"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    reset_config_cache()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_config


def configure(cfg, **paths):
    data = yaml.safe_load(cfg.read_text())
    for key, value in paths.items():
        if key == "language_pack":
            data[key] = value
        else:
            data.setdefault("paths", {})[key] = value
    cfg.write_text(yaml.safe_dump(data))
    reset_config_cache()


def run(argv, capsys):
    with pytest.raises(SystemExit) as info:
        main(argv)
    cap = capsys.readouterr()
    return info.value.code, cap.out, cap.err


def assert_clean_error(err, path):
    assert "error[" in err
    assert str(path) in err
    assert any(line.startswith("hint:") for line in err.splitlines())
    assert "Traceback" not in err


def test_non_utf8_config(env, capsys, monkeypatch):
    env.write_bytes(BAD)
    reset_config_cache()
    code, _o, err = run(["lanes", "check"], capsys)
    assert code != 0
    assert_clean_error(err, env)


@pytest.mark.parametrize("key", ["language_pack", "concurrency", "lanes"])
def test_non_utf8_file_named_by_config(env, tmp_path, capsys, key):
    bad = tmp_path / f"{key}.yaml"
    bad.write_bytes(BAD)
    configure(env, **{key: str(bad)})
    code, _o, err = run(["lanes", "check"], capsys)
    assert code != 0
    assert_clean_error(err, bad)


def test_missing_ledger(env, tmp_path, capsys):
    missing = tmp_path / "nope.yaml"
    configure(env, lanes=str(missing))
    code, _o, err = run(["lanes", "check"], capsys)
    assert code == 1
    assert "error[NOT_FOUND]:" in err
    assert_clean_error(err, missing)


def test_missing_ledger_json(env, tmp_path, capsys):
    configure(env, lanes=str(tmp_path / "nope.yaml"))
    code, out, _e = run(["lanes", "check", "--json"], capsys)
    assert code == 1
    err = json.loads(out)["error"]
    assert err["code"] == "NOT_FOUND" and err["hint"]


def test_verify_non_utf8_body_json(env, tmp_path, capsys):
    body = tmp_path / "body.md"
    body.write_bytes(BAD)
    code, out, _e = run(["verify", "design", "--body-file", str(body), "--json"], capsys)
    assert code != 0
    err = json.loads(out)["error"]
    assert str(body) in err["message"] and err["hint"]


def test_verify_non_utf8_labels_and_prev_report(env, tmp_path, capsys):
    body = tmp_path / "body.md"
    body.write_text("x")
    bad = tmp_path / "bad.txt"
    bad.write_bytes(BAD)
    code, _o, err = run(
        ["verify", "design", "--body-file", str(body), "--labels-file", str(bad)], capsys
    )
    assert code != 0
    assert_clean_error(err, bad)
    code, _o, err = run(
        ["verify", "design", "--body-file", str(body), "--prev-report", str(bad)], capsys
    )
    assert code != 0
    assert_clean_error(err, bad)


def test_non_utf8_target_checks(env, tmp_path, capsys):
    import subprocess

    from ghdag.forge import get_forge

    def git(*args):
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)

    origin = tmp_path / "origin.git"
    work = tmp_path / "target"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (work / "a.txt").write_text("x")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "main")
    git("fetch", "-q", "origin")
    checks = work / ".issuesmith" / "checks.yaml"
    checks.parent.mkdir()
    checks.write_bytes(BAD)
    issue = get_forge().issue_create("t", "body")

    code, _o, err = run(
        [
            "dispatch",
            "verify",
            f"issue_number={issue}",
            "base_branch=main",
            f"worktree_path={work}",
        ],
        capsys,
    )

    assert code == 1
    assert "Traceback" not in err
    comments = get_forge().get_issue_comments(issue)
    assert any(
        str(checks) in c["body"] and "not valid UTF-8" in c["body"] for c in comments
    )


def test_preflight_missing_files_hint(env, tmp_path, capsys):
    body = tmp_path / "b.md"
    body.write_text("x")
    _c, _o, err = run(["gate-preflight", "--step", "design", "--body-file", str(tmp_path / "m")], capsys)
    assert "hint:" in err
    _c, _o, err = run(
        ["gate-preflight", "--step", "design", "--body-file", str(body), "--labels-file", str(tmp_path / "m")],
        capsys,
    )
    assert "hint:" in err


@pytest.mark.parametrize("argv", [["deps", "check", "999"], ["convert-to-milestone", "999"]])
def test_not_found_issue_hint(env, capsys, argv):
    _c, _o, err = run(argv, capsys)
    assert "error[GITHUB_API_ERROR]:" in err
    assert "hint:" in err and "repo" in err


def test_non_utf8_workflow_file(env, tmp_path, capsys):
    from ghdag.forge import get_forge

    bad = tmp_path / "workflow.yaml"
    bad.write_bytes(BAD)
    configure(env, workflow=str(bad))
    issue = get_forge().issue_create("t", "body")
    code, _o, err = run(["convert-to-milestone", str(issue)], capsys)
    assert code == 1
    assert "error[CONFIG_ERROR]:" in err
    assert_clean_error(err, bad)
