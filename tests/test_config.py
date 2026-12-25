import pytest
import yaml

from issuesmith.config import ApiBrakeConfig, ConfigError, load_config
from issuesmith.lines import extract_line

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"
def load_timeout(pytestconfig, tmp_path, role, **timeout):
    (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump({**yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text()), "engines": {role: {"heavy": [["cursor", "auto"]], **timeout}}}))
    return load_config(tmp_path / "issuesmith.yaml").engines[role].timeout_sec
@pytest.mark.parametrize("value", ["abc", [1], True])
def test_non_numeric_timeout_raises_config_error_naming_key_and_value(pytestconfig, tmp_path, value):
    error = pytest.raises(ConfigError, load_timeout, pytestconfig, tmp_path, "review", timeout_sec=value).value
    assert "engines.review.timeout_sec" in error.message and f"{type(value).__name__}: {value!r}" in error.hint
@pytest.mark.parametrize("role, timeout, expected", [("review", {"timeout_sec": v}, e) for v, e in [(90, 90.0), (90.5, 90.5), ("90", 90.0), (0, 0.0), (None, 0.0)]] + [("review", {}, 0.0), ("design", {}, 1800.0)])
def test_numeric_null_or_missing_timeout_loads_as_float(pytestconfig, tmp_path, role, timeout, expected):
    assert load_timeout(pytestconfig, tmp_path, role, **timeout) == expected
def test_extracted_develop_line_loads_bundled_engine_routes(tmp_path):
    assert {r: (e.heavy, e.timeout_sec) for r, e in load_config((extract_line("develop", tmp_path), tmp_path / "issuesmith.yaml")[1]).engines.items()} == {"design": ((("claude", "claude-opus-5-5"),), 1800), "implementation": ((("cursor", "composer-2.5"),), 3600), "review": ((("claude", "claude-opus-5-5"),), 1800)}
def load_with(pytestconfig, tmp_path, **overrides):
    (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump({**yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text()), **overrides}))
    return load_config(tmp_path / "issuesmith.yaml")
@pytest.mark.parametrize("key, value, needle", [("engines", [], "engines"), ("steps", "x", "steps"), ("andon", 1, "andon"), ("engines", {"review": ["x"]}, "engines.review"), ("timezone", "Not/AZone", "timezone")])
def test_wrong_typed_section_or_invalid_timezone_raises_config_error_naming_key(pytestconfig, tmp_path, key, value, needle):
    assert needle in pytest.raises(ConfigError, load_with, pytestconfig, tmp_path, **{key: value}).value.message
def test_null_section_loads_defaults(pytestconfig, tmp_path):
    assert load_with(pytestconfig, tmp_path, paths=None).paths.queue == (tmp_path / "jobs/issuesmith-queue.jsonl").resolve()
@pytest.mark.parametrize("use_env", [False, True])
def test_missing_explicit_config_file_raises_not_found(tmp_path, monkeypatch, use_env):
    missing = tmp_path / "missing.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(missing))
    error = pytest.raises(ConfigError, load_config, None if use_env else missing).value
    assert error.code == "NOT_FOUND" and str(missing) in error.hint
def test_api_brake_config_default(pytestconfig, tmp_path):
    assert isinstance(load_with(pytestconfig, tmp_path).api_brake, ApiBrakeConfig)


def test_extracted_develop_line_milestone_chain_enabled_auto(tmp_path):
    cfg = load_config((extract_line("develop", tmp_path), tmp_path / "issuesmith.yaml")[1])
    assert cfg.milestone_chain.enabled is True
    assert cfg.milestone_chain.mode == "auto"


@pytest.mark.parametrize(
    "overrides, msg_pair, hint_needle",
    [
        (
            {"milestone_label": "scope:not-in-any-phase"},
            ("milestone_label", "preconditions"),
            "remove milestone_label",
        ),
        (
            {"milestone_chain": {"enabled": False, "mode": "auto"}},
            ("milestone_label", "milestone_chain.enabled"),
            "milestone_chain.mode: manual",
        ),
        (
            {"milestone_label": None, "milestone_chain": {"enabled": True}},
            ("milestone_chain.enabled", "milestone_label"),
            "milestone_chain.enabled: false",
        ),
        (
            {"milestone_chain": {"enabled": True, "mode": "manual"}},
            ("milestone_chain.enabled", "milestone_chain.mode"),
            "milestone_chain.enabled: false",
        ),
    ],
)
def test_inconsistent_split_settings_raise_config_error(
    pytestconfig, tmp_path, overrides, msg_pair, hint_needle
):
    error = pytest.raises(
        ConfigError, load_with, pytestconfig, tmp_path, **overrides
    ).value
    assert msg_pair[0] in error.message and msg_pair[1] in error.message
    assert hint_needle in error.hint


def test_split_settings_load_when_chain_enabled(pytestconfig, tmp_path):
    cfg = load_with(
        pytestconfig,
        tmp_path,
        milestone_chain={"enabled": True, "mode": "auto"},
    )
    assert cfg.milestone_chain.enabled and cfg.milestone_label


def test_split_settings_load_manual_mode_with_label_and_split(pytestconfig, tmp_path):
    cfg = load_with(pytestconfig, tmp_path, milestone_chain={"mode": "manual"})
    assert cfg.milestone_chain.mode == "manual" and not cfg.milestone_chain.enabled


def test_split_settings_load_when_none_configured(pytestconfig, tmp_path):
    base = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    base.pop("milestone_label", None)
    base.pop("milestone_chain", None)
    for ph in base["phases"]:
        if ph.get("name") == "split":
            ph["preconditions"] = ["design-done"]
    (tmp_path / "issuesmith.yaml").write_text(yaml.safe_dump(base))
    cfg = load_config(tmp_path / "issuesmith.yaml")
    assert cfg.milestone_label is None


def test_invalid_milestone_chain_mode_raises_invalid_value(pytestconfig, tmp_path):
    error = pytest.raises(
        ConfigError,
        load_with,
        pytestconfig,
        tmp_path,
        milestone_chain={"mode": "bogus"},
    ).value
    assert error.code == "INVALID_VALUE" and "milestone_chain.mode" in error.message

@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1, -0.5])
def test_non_finite_or_negative_timeout_raises_config_error(pytestconfig, tmp_path, value):
    error = pytest.raises(ConfigError, load_timeout, pytestconfig, tmp_path, "review", timeout_sec=value).value
    assert "engines.review.timeout_sec" in error.message
    assert "finite number >= 0" in error.message
