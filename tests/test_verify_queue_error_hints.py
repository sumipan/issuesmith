import pytest
import yaml

import issuesmith.cli
import issuesmith.queue
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.config import reset_config_cache
from issuesmith.queue_store import QueueValidationError


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    cfg = {
        "repo": "example/repo",
        "steps": {"design": {"module": "issuesmith.lines.develop.design", "verify": "design_doc"}},
        "phases": [{"name": "design", "role": "design", "entry_step": "design", "handler": "design"}],
        "paths": {
            "queue": str(tmp_path / "jobs/queue.jsonl"),
            "queue_state": str(tmp_path / "jobs/state.json"),
            "queue_lock": str(tmp_path / "jobs/queue.lock"),
            "exec_jsonl": str(tmp_path / "jobs/exec.jsonl"),
            "done_dir": str(tmp_path / "jobs/done"),
        },
    }
    (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(tmp_path / "issuesmith.yaml"))
    monkeypatch.chdir(tmp_path)
    reset_config_cache()
    yield
    reset_config_cache()


def _assert_error(capsys, code, message, exc):
    assert exc.value.code == ERROR_EXIT[code]
    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == f"error[{code}]: {message}"
    assert any(line.startswith("hint: ") for line in lines[1:])
    return lines


CASES = [
    ("NOT_FOUND", lambda t: f"body file {str(t / 'missing.md')!r} does not exist", lambda t: ["verify", "design", "--body-file", str(t / "missing.md")]),
    ("NOT_FOUND", lambda t: f"labels file {str(t / 'missing.txt')!r} does not exist", lambda t: ["verify", "design", "--body-file", str(t / "body.md"), "--labels-file", str(t / "missing.txt")]),
    ("INVALID_VALUE", lambda t: "--labels-file requires --body-file", lambda t: ["verify", "design", "1", "--labels-file", "x"]),
    ("INVALID_VALUE", lambda t: "--json requires --body-file", lambda t: ["verify", "design", "1", "--json"]),
    ("INVALID_VALUE", lambda t: "--dry-run cannot be used with --body-file", lambda t: ["verify", "design", "--body-file", str(t / "body.md"), "--dry-run"]),
    ("INVALID_VALUE", lambda t: "--no-apply-deterministic cannot be used with --body-file", lambda t: ["verify", "design", "--body-file", str(t / "body.md"), "--no-apply-deterministic"]),
    ("MISSING_ARGUMENT", lambda t: "the following arguments are required: issue_number", lambda t: ["verify", "design"]),
]


@pytest.mark.parametrize("code, message, argv", CASES)
def test_verify_errors_print_hint(capsys, tmp_path, code, message, argv):
    (tmp_path / "body.md").write_text("body", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        issuesmith.cli.main(argv(tmp_path))
    _assert_error(capsys, code, message(tmp_path), exc)


def test_dequeue_unknown_request_prints_hint(capsys):
    with pytest.raises(SystemExit) as exc:
        issuesmith.cli.main(["queue", "dequeue", "--request-id", "nope"])
    lines = _assert_error(capsys, "NOT_FOUND", "request nope is not queued", exc)
    assert "queue status" in next(l for l in lines if l.startswith("hint: "))


def test_enqueue_validation_error_prints_exception_hint(capsys, monkeypatch):
    def boom(self, **kwargs):
        raise QueueValidationError("bad value", hint="use a good value")

    monkeypatch.setattr(issuesmith.queue.QueueStore, "enqueue", boom)
    rc = issuesmith.queue.main(
        ["enqueue", "--issue", "1", "--phase", "design", "--source", "t", "--actor-kind", "human",
         "--priority", "normal", "--requested-by", "me"]
    )
    assert rc == ERROR_EXIT["INVALID_VALUE"]
    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == "error[INVALID_VALUE]: bad value"
    assert "hint: use a good value" in lines
