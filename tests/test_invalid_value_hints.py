import pytest

from issuesmith.context_hook import parse_issue_metadata
from issuesmith.contract import Andon, RetryReason, RetrySignal, StepResult
from issuesmith.errors import InvalidValueError


def _retry():
    return RetrySignal(reason=RetryReason.QUOTA_PAUSED)


def _andon():
    return Andon(kind="blocked")


STEP_CASES = [
    (dict(status="bogus"), "invalid status 'bogus'", "StepResult.done"),
    (dict(status="done", retry=_retry()), "retry set but status is 'done'", "RetrySignal"),
    (dict(status="retry"), "status is 'retry' but retry is not set", "RetrySignal"),
    (dict(status="done", andon=_andon()), "andon set but status is 'done'", "StepResult.from_andon"),
    (dict(status="andon"), "status is 'andon' but andon is not set", "StepResult.from_andon"),
    (
        dict(status="retry", retry=_retry(), markers=["X"]),
        "markers set but status is 'retry'",
        "StepResult.done",
    ),
]


@pytest.mark.parametrize("kwargs,message,needle", STEP_CASES)
def test_step_result_errors(kwargs, message, needle):
    with pytest.raises(InvalidValueError) as ei:
        StepResult(**kwargs)
    exc = ei.value
    assert exc.code == "INVALID_VALUE"
    assert exc.hint
    assert str(exc) == message
    assert needle in exc.hint


META_CASES = [
    ("no block here", "Issue body has no code block"),
    (
        "```python\nx = 1\n```",
        "leading code block of the Issue body is not yaml (lang='python')",
    ),
    ("```yaml\n\n```", "YAML metadata block of the Issue body is empty"),
    (
        "```yaml\n- a\n- b\n```",
        "YAML metadata of the Issue body must be a dict (got list)",
    ),
]


@pytest.mark.parametrize("body,message", META_CASES)
def test_parse_issue_metadata_errors(body, message):
    with pytest.raises(InvalidValueError) as ei:
        parse_issue_metadata(body)
    exc = ei.value
    assert exc.code == "INVALID_VALUE"
    assert str(exc) == message
    for needle in ("```yaml", "target_repo", "base_branch", "allow_paths"):
        assert needle in exc.hint


def test_still_value_error():
    with pytest.raises(ValueError):
        StepResult(status="bogus")
    with pytest.raises(ValueError):
        parse_issue_metadata("nothing")
