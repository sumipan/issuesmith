import pytest
import yaml

from issuesmith.config import ApiBrakeConfig, ApiBreakConfig, ConfigError, load_config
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
def test_api_brake_config_and_alias(pytestconfig, tmp_path):
    assert isinstance(load_with(pytestconfig, tmp_path).api_brake, ApiBrakeConfig) and ApiBreakConfig is ApiBrakeConfig
