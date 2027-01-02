"""Behaviour of ``issuesmith.context_hook``: ``build_context``, ``validate_issue_metadata``, ``main``.

Only process boundaries are faked: the forge is the ghdag local forge under
``tmp_path`` and the configuration file lives in ``tmp_path``.

Absolute ``allow_paths`` entries and entries with a ``..`` segment are refused.
A body without a YAML block is accepted on purpose: the design handler
dispatches Issues before their YAML block exists.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import list_open
from issuesmith.config import get_config, reset_config_cache
from issuesmith.context_hook import build_context, main, validate_issue_metadata

TARGET = "example/target-repo"
_FRESH_ID = re.compile(r"^issue-(\d+)-[0-9a-f]{8}$")


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {
        **(data.get("paths") or {}),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "external_dir": str(tmp_path / "external"),
    }
    data["supported_repos"] = sorted({*data.get("supported_repos", []), TARGET})
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


def _body(allow_paths: list[str] | None = None, **extra: object) -> str:
    meta: dict = {"target_repo": TARGET, "base_branch": "develop"}
    meta["allow_paths"] = ["src/**"] if allow_paths is None else allow_paths
    meta.update(extra)
    return "```yaml\n" + yaml.safe_dump(meta) + "```\n\nDesign text.\n"


def _create(body: str) -> int:
    return get_forge().issue_create("title", body)


def _marker(n: int, hexid: str) -> str:
    return f"<!-- pipeline-branch: feat/issue-{n}-{hexid} -->"


def _issue_json(env: Path, n: int) -> Path:
    return env / "forge" / ".forge" / "issues" / f"{n}.json"


def _comments_file(env: Path, n: int) -> Path:
    return env / "forge" / ".forge" / "issues" / f"{n}.comments.jsonl"


def _add_comment_by(env: Path, n: int, author: str, body: str) -> None:
    get_forge().issue_comment(n, "placeholder")
    path = _comments_file(env, n)
    lines = path.read_text().splitlines()
    last = json.loads(lines[-1])
    last.update(body=body, author=author, user={"login": author})
    lines[-1] = json.dumps(last)
    path.write_text("\n".join(lines) + "\n")


def test_context_fields_from_yaml(env):
    n = _create("unused")
    body = _body(["src/**", "tests/*.py"])
    ctx = build_context(n, body=body)

    cfg = get_config()
    external_rel = cfg.paths.external_dir.relative_to(cfg.root)
    pid = ctx["pipeline_id"]
    assert _FRESH_ID.match(pid)
    assert ctx["target_repo"] == TARGET
    assert ctx["allow_paths"] == "- src/**\n- tests/*.py"
    assert ctx["base_branch"] == "develop"
    assert ctx["branch"] == f"feat/{pid}"
    assert ctx["worktree_path"] == f"{external_rel}/target-repo/worktrees/{pid}"
    assert ctx["reuse_source"] == "none"


def test_pipeline_id_restored_from_last_matching_comment(env):
    n = _create("unused")
    client = get_forge()
    client.issue_comment(n, _marker(n, "aaaa1111"))
    client.issue_comment(n, _marker(n, "bbbb2222"))
    client.issue_comment(n, _marker(n + 100, "cccc3333"))

    ctx = build_context(n, body=_body())

    assert ctx["pipeline_id"] == f"issue-{n}-bbbb2222"
    assert ctx["branch"] == f"feat/issue-{n}-bbbb2222"
    assert ctx["reuse_source"] == "comment"


def test_untrusted_comment_author_is_ignored(env):
    n = _create(_body())
    path = _issue_json(env, n)
    data = json.loads(path.read_text())
    data["user"] = {"login": "alice"}
    path.write_text(json.dumps(data))
    _add_comment_by(env, n, "local", _marker(n, "aaaa1111"))
    _add_comment_by(env, n, "alice", _marker(n, "bbbb2222"))

    ctx = build_context(n)

    assert ctx["pipeline_id"] == f"issue-{n}-aaaa1111"
    assert ctx["reuse_source"] == "comment"


def test_only_untrusted_comment_does_not_set_pipeline_id(env):
    n = _create(_body())
    path = _issue_json(env, n)
    data = json.loads(path.read_text())
    data["user"] = {"login": "alice"}
    path.write_text(json.dumps(data))
    _add_comment_by(env, n, "mallory", _marker(n, "bbbb2222"))

    ctx = build_context(n)

    assert ctx["pipeline_id"] != f"issue-{n}-bbbb2222"
    assert _FRESH_ID.match(ctx["pipeline_id"])
    assert ctx["reuse_source"] == "none"


def _run_main_expecting_andon(n: int, monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["context_hook", str(n)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code not in (0, None)
    andons = [a for a in list_open(get_forge()) if a.issue == n]
    assert any(a.step == "context_hook" for a in andons)


@pytest.mark.parametrize(
    "bad_path",
    [
        "src/a b.py",
        "src/x;rm",
        "/etc/passwd",
        "../outside.py",
    ],
)
def test_invalid_allow_path_raises_andon_through_main(env, monkeypatch, bad_path):
    n = _create(_body([bad_path]))
    _run_main_expecting_andon(n, monkeypatch)


def test_missing_yaml_block_is_accepted_for_the_design_handler(env, monkeypatch, capsys):
    """The design handler dispatches Issues before their yaml block exists.

    The design step writes the block, and ``design_lint`` on ``prepare`` rejects
    a body without metadata, so raising an andon here would stop every new Issue.
    """
    from issuesmith.ops import publish as _publish

    n = _create("plain text, no yaml block at all\n")
    monkeypatch.setattr(sys, "argv", ["context_hook", str(n)])

    main()

    ctx = json.loads(capsys.readouterr().out)
    assert ctx["allow_paths"] == _publish._UNRESTRICTED_ALLOW_PATHS
    assert not [a for a in list_open(get_forge()) if a.issue == n and a.step == "context_hook"]


def test_dotted_file_names_are_not_dotdot_segments(env):
    meta = {"target_repo": TARGET, "allow_paths": ["src/a..b.py", "..hidden/x"]}
    assert validate_issue_metadata(meta) == []


def test_explicit_body_is_not_reread_from_forge(env):
    n = _create(_body(["old/**"]))

    ctx = build_context(n, body=_body(["new/**"]))

    assert ctx["allow_paths"] == "- new/**"


def test_main_prints_one_json_object(env, monkeypatch, capsys):
    n = _create(_body(["src/**"]))
    monkeypatch.setattr(sys, "argv", ["context_hook", str(n)])

    main()

    out = capsys.readouterr().out
    ctx = json.loads(out)
    assert {"pipeline_id", "branch", "allow_paths"} <= ctx.keys()
    assert ctx["branch"] == f"feat/{ctx['pipeline_id']}"
    assert ctx["allow_paths"] == "- src/**"


@pytest.mark.parametrize("argv", [["context_hook"], ["context_hook", "abc"]])
def test_main_rejects_missing_or_non_numeric_issue_number(env, monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code not in (0, None)


def test_validate_issue_metadata_target_repo_violations(env):
    missing = validate_issue_metadata({"allow_paths": ["src/**"]})
    assert [(v.code, v.field) for v in missing] == [("missing_required", "target_repo")]

    unsupported = validate_issue_metadata(
        {"target_repo": "nobody/unsupported", "allow_paths": ["src/**"]}
    )
    assert [(v.code, v.field) for v in unsupported] == [
        ("unsupported_repo", "target_repo")
    ]


def test_fetch_failure_hint_names_token_and_dotenv(env, monkeypatch):
    from issuesmith import context_hook
    from issuesmith.errors import IssuesmithError

    monkeypatch.setattr(context_hook, "_fetch_issue_body_from_api", lambda n: None)

    with pytest.raises(IssuesmithError) as caught:
        build_context(7)

    assert caught.value.code == "NOT_FOUND"
    hint = caught.value.hint
    assert "GITHUB_TOKEN" in hint
    assert "the runner and the watcher" in hint
    assert ".env is not loaded automatically" in hint


class _RemoteForge:
    """Non-local forge double: comments are served and authors are checked via API."""

    repo = "example/issues-repo"

    def __init__(self, comments, token_login, permissions):
        self._comments = comments
        self._token_login = token_login
        self._permissions = permissions

    def get_issue_comments(self, number):
        return self._comments

    def graphql(self, query):
        return {"viewer": {"login": self._token_login}}

    def api_request(self, path, **kwargs):
        login = path.rsplit("/", 2)[-2]
        return {"permission": self._permissions.get(login, "read")}


def _patch_remote(monkeypatch, client):
    monkeypatch.setattr("ghdag.forge.get_forge", lambda *a, **k: client)


def test_pipeline_branch_by_reader_not_restored_by_build_context(env, monkeypatch):
    n = 4242
    client = _RemoteForge(
        [{"id": 1, "author": "reader", "body": _marker(n, "bbbb2222")}],
        token_login="bot",
        permissions={"reader": "read"},
    )
    _patch_remote(monkeypatch, client)

    ctx = build_context(n, body=_body())

    assert ctx["pipeline_id"] != f"issue-{n}-bbbb2222"
    assert ctx["reuse_source"] != "comment"


def test_pipeline_branch_by_token_login_restored_by_build_context(env, monkeypatch):
    n = 4243
    client = _RemoteForge(
        [
            {"id": 1, "author": "bot", "body": _marker(n, "aaaa1111")},
            {"id": 2, "author": "reader", "body": _marker(n, "bbbb2222")},
        ],
        token_login="bot",
        permissions={"reader": "read"},
    )
    _patch_remote(monkeypatch, client)

    ctx = build_context(n, body=_body())

    assert ctx["pipeline_id"] == f"issue-{n}-aaaa1111"
    assert ctx["reuse_source"] == "comment"


def test_build_context_survives_forge_construction_failure(env, monkeypatch):
    n = 4244
    calls = {"n": 0}
    client = _RemoteForge(
        [{"id": 1, "author": "bot", "body": _marker(n, "aaaa1111")}], "bot", {}
    )

    def fake_get_forge(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return client  # comment fetch
        raise RuntimeError("GITHUB_TOKEN is not set")

    monkeypatch.setattr("ghdag.forge.get_forge", fake_get_forge)

    ctx = build_context(n, body=_body())

    assert ctx["reuse_source"] != "comment"
