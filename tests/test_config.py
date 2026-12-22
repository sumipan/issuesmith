import pytest
import yaml

from issuesmith.config import ConfigError, load_config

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
