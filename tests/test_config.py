"""tests for issuesmith.config — load order, path resolution, builtin defaults."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import ConfigError, load_config, reset_config_cache
from issuesmith.errors import IssuesmithError

# repo is required (#3081).
_LEGACY_REPO = "example/host"


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


def test_engines_heavy_duplicate_raises():
    """Refs sumipan/nexus#6682 — duplicate engines in heavy raise ConfigError."""
    from issuesmith.config import _build_engines

    with pytest.raises(ConfigError, match="duplicate engine"):
        _build_engines(
            {"design": {"heavy": [["claude", "a"], ["claude", "b"]], "timeout_sec": 60}}
        )


def test_legacy_engine_keys_rejected():
    """Refs sumipan/nexus#6682 AC4 — legacy engine keys raise ConfigError mentioning heavy."""
    from issuesmith.config import _build_engines

    with pytest.raises(ConfigError, match="heavy"):
        _build_engines({"design": {"allowed": ["claude"]}})
    with pytest.raises(ConfigError, match="heavy"):
        _build_engines(
            {
                "design": {
                    "default_model": {"claude": "m"},
                    "heavy": [["claude", "m"]],
                    "timeout_sec": 1,
                }
            }
        )
    with pytest.raises(ConfigError, match="heavy"):
        _build_engines(
            {
                "design": {
                    "light_model": {"claude": "m"},
                    "heavy": [["claude", "m"]],
                    "timeout_sec": 1,
                }
            }
        )


def test_light_engine_not_in_heavy_rejected():
    """Refs sumipan/nexus#6682 AC6 — light engines must appear in heavy."""
    from issuesmith.config import _build_engines

    with pytest.raises(ConfigError, match="light"):
        _build_engines(
            {
                "design": {
                    "heavy": [["claude", "a"]],
                    "light": [["cursor", "b"]],
                    "timeout_sec": 1,
                }
            }
        )


def test_host_is_repo_checkout_rejects_non_bool(tmp_path, monkeypatch):
    """Refs sumipan/nexus#6836."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": _LEGACY_REPO, "host_is_repo_checkout": "false"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()

    with pytest.raises(
        ConfigError,
        match=r"host_is_repo_checkout must be true or false",
    ):
        load_config()




def test_derived_allow_unknown_key_raises(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "derived_allow": {"ledger_globs": [], "tests_glob": "tests/**"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="tests_glob"):
        load_config()


def _load_with(tmp_path, monkeypatch, extra: dict):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo", **extra}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return load_config()


def test_scope_size_overrides(tmp_path, monkeypatch):
    cfg = _load_with(
        tmp_path,
        monkeypatch,
        {
            "scope_size": {
                "max_files": 12,
                "max_concerns": 3,
            }
        },
    )
    assert cfg.scope_size.max_files == 12
    assert cfg.scope_size.max_concerns == 3


@pytest.mark.parametrize(
    "section",
    [
        {"max_files": 0},
        {"max_concerns": 0},
        {"max_files": "8"},
        {"max_concerns": 1.5},
        {"max_files": True},
    ],
)
def test_scope_size_invalid_values_raise(tmp_path, monkeypatch, section):
    with pytest.raises(ConfigError, match="scope_size"):
        _load_with(tmp_path, monkeypatch, {"scope_size": section})


def _load_derived_allow(tmp_path, monkeypatch, derived_allow):
    data = {"repo": "example/repo"}
    if derived_allow is not None:
        data["derived_allow"] = derived_allow
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return load_config().derived_allow


def test_derived_allow_ledger_globs_default(tmp_path, monkeypatch):
    """ledger_globs defaults to the conventions ratchet ledgers (#4791)."""
    cfg = _load_derived_allow(tmp_path, monkeypatch, None)
    assert cfg.ledger_globs == ("tests/conventions/known_*.txt",)


def test_derived_allow_ledger_globs_loaded(tmp_path, monkeypatch):
    cfg = _load_derived_allow(tmp_path, monkeypatch, {"ledger_globs": ["a/known_*.txt"]})
    assert cfg.ledger_globs == ("a/known_*.txt",)
    cfg = _load_derived_allow(tmp_path, monkeypatch, {"ledger_globs": []})
    assert cfg.ledger_globs == ()


@pytest.mark.parametrize("value", ["a/*.txt", [1], {"a": "b"}, None])
def test_derived_allow_ledger_globs_invalid_raises(tmp_path, monkeypatch, value):
    with pytest.raises(ConfigError, match="ledger_globs must be a list of strings"):
        _load_derived_allow(tmp_path, monkeypatch, {"ledger_globs": value})


def test_path_env_prefixes_default_empty(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert load_config().path_env_prefixes == ()


def test_path_env_prefixes_invalid_type_raises(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "path_env_prefixes": "x"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="path_env_prefixes must be a list"):
        load_config()


def test_observe_workflows_default_empty(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert load_config().observe.workflows == ()


def test_observe_workflows_skips_issuesmith_name(tmp_path, monkeypatch):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/repo",
                "label_namespace": "issuesmith",
                "observe": {"workflows": [{"name": "issuesmith"}, {"name": "bump"}]},
            },
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    assert [wf.name for wf in load_config().observe.workflows] == ["bump"]


@pytest.mark.parametrize(
    "observe_raw,match",
    [
        ({"workflows": "nope"}, "observe.workflows must be a list"),
        ({"workflows": [{}]}, "name is required"),
        ({"workflows": [{"name": "a"}, {"name": "a"}]}, "duplicate name"),
    ],
)
def test_observe_workflows_invalid_raises(tmp_path, monkeypatch, observe_raw, match):
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "observe": observe_raw}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match=match):
        load_config()


def _main_health_yaml(tmp_path: Path, main_health: dict) -> Path:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "observe": {"main_health": main_health},
        }),
        encoding="utf-8",
    )
    return cfg_path


@pytest.mark.parametrize("bad", ["false", 0, 1, None])
def test_main_health_halt_on_red_non_bool_raises(tmp_path, monkeypatch, bad):
    wt = tmp_path / "wt"
    wt.mkdir()
    cfg_path = _main_health_yaml(
        tmp_path,
        {
            "worktree": str(wt),
            "command": "python -m pytest -q",
            "halt_on_red": bad,
        },
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="halt_on_red"):
        load_config()


def test_tests_section_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8372 — host ``tests:`` section is no longer valid configuration."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "tests": {"python_bin_command": ["python3"]},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path)
    assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"


def test_lint_section_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8372 — host ``lint:`` section is no longer valid configuration."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "lint": {"command": ["ruff", "check"]},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path)
    assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"


def test_target_remotes_rejects_unsupported_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/nexus#7391 AC5 — target_remotes keys must be in supported_repos."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/host",
            "supported_repos": ["a/b"],
            "target_remotes": {"c/d": "/tmp/x.git"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="supported_repos"):
        load_config(cfg_path)


@pytest.mark.parametrize(
    "fragment,match",
    [
        ({"derived_allow": {"bogus": 1}}, r"derived_allow\.bogus"),
    ],
)
def test_command_gate_config_rejects_invalid_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fragment: dict,
    match: str,
) -> None:
    """Refs sumipan/issuesmith#7788 AC7 — derived_allow config validation."""
    cfg_path = tmp_path / "issuesmith.yaml"
    data = {
        "repo": "example/repo",
        "phases": [
            {
                "name": "develop",
                "role": "implementation",
                "entry_step": "prepare",
                "handler": "develop",
            }
        ],
        **fragment,
    }
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match=match):
        load_config(cfg_path)


def test_tests_rejects_legacy_marker_config_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8372 — legacy ``tests:`` section is rejected as unknown top-level key."""
    removed_key = "readme_" + "contract_marker"
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "phases": [
                {
                    "name": "develop",
                    "role": "implementation",
                    "entry_step": "prepare",
                    "handler": "develop",
                }
            ],
            "tests": {removed_key: "x"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path)
    assert exc_info.value.code == "CONFIG_UNKNOWN_KEY"


def test_version_policy_defaults_to_auto(tmp_path, monkeypatch):
    """Refs #7789 AC1 — omitted version section defaults to auto."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    cfg = load_config()
    assert cfg.version.policy == "auto"


@pytest.mark.parametrize(
    "version_raw,match",
    [
        ({"policy": "bogus"}, "version.policy"),
        ({"policy": "none", "extra": 1}, r"version\.extra"),
    ],
)
def test_version_rejects_unknown_policy_and_keys(
    tmp_path, monkeypatch, version_raw, match,
):
    """Refs #7789 AC3 — invalid policy and extra keys raise ConfigError."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "version": version_raw}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match=match):
        load_config()


def test_clone_url_resolves_target_remotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/nexus#7391 AC6 — clone_url resolves paths and keeps SSH URLs."""
    rel_bare = tmp_path.parent / "b.git"
    rel_bare.mkdir()
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "repo": "example/host",
            "supported_repos": ["a/b", "a/c", "a/d"],
            "target_remotes": {
                "a/b": "../b.git",
                "a/c": "ssh://git@example.com/c.git",
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    cfg = load_config(cfg_path)
    assert cfg.clone_url("a/b") == str(rel_bare.resolve())
    assert cfg.clone_url("a/c") == "ssh://git@example.com/c.git"
    assert cfg.clone_url("a/d") == "https://github.com/a/d.git"


def test_invalid_yaml_raises_config_error_with_path_hint(tmp_path, monkeypatch):
    """Refs sumipan/issuesmith#8128 — broken YAML surfaces ConfigError with path hint."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text("repo: [\n", encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError) as excinfo:
        load_config(cfg_path)
    assert excinfo.value.code == "CONFIG_ERROR"
    assert str(cfg_path) in (excinfo.value.hint or "")


def test_invalid_scalar_type_reports_key_path(tmp_path, monkeypatch):
    """Refs sumipan/issuesmith#8128 — non-integer concurrency.default reports key path."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "example/repo", "concurrency": {"default": "nope"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError) as excinfo:
        load_config()
    assert "concurrency.default" in excinfo.value.message


def test_config_error_preserves_value_error_mro():
    """Refs sumipan/issuesmith#8128 — ConfigError remains a ValueError subclass."""
    assert issubclass(ConfigError, IssuesmithError)
    assert issubclass(ConfigError, ValueError)


def test_external_leak_yaml_section_rejected(tmp_path, monkeypatch):
    """Refs sumipan/nexus#8234 — issuesmith.yaml no longer supports external_leak:."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/app",
                "external_leak": {"cjk_free_external_targets": False},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="external_leak"):
        load_config(cfg_path)


def test_milestone_label_loaded_from_yaml(tmp_path, monkeypatch):
    """Refs #9819 — milestone_label round-trips through load_config."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": _LEGACY_REPO,
                "milestone_label": "scope:milestone",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    from issuesmith.config import get_config

    assert get_config().milestone_label == "scope:milestone"


def test_milestone_label_defaults_to_none(tmp_path, monkeypatch):
    """Refs #9819 — omitted milestone_label is None."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": _LEGACY_REPO, "milestone_label": None}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    from issuesmith.config import _build_milestone_label, get_config

    assert get_config().milestone_label is None
    # conftest injects milestone_label when the key is absent, so check omission directly.
    assert _build_milestone_label({"repo": _LEGACY_REPO}) is None


def test_milestone_label_rejects_non_string(tmp_path, monkeypatch):
    """Refs #9819 — invalid milestone_label raises ConfigError."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": _LEGACY_REPO, "milestone_label": 1}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(ConfigError, match="milestone_label"):
        load_config(cfg_path)


def test_split_and_implementation_phase_names(tmp_path, monkeypatch):
    """Refs #9819 — phase helpers follow preconditions / excludes."""
    from tests.conftest import NEXUS_TEST_PHASES

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": _LEGACY_REPO,
                "milestone_label": "scope:milestone",
                "phases": NEXUS_TEST_PHASES,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    from issuesmith.config import get_config

    cfg = get_config()
    assert cfg.split_phase().name == "sub"
    assert cfg.implementation_phase().name == "develop"


def test_default_workflow_path_is_folder_definition(tmp_path, monkeypatch):
    """Refs #9239 AC1."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    cfg = load_config()
    assert cfg.paths.workflow == cfg_path.parent / "workflows/issuesmith/workflow.yml"


def test_explicit_legacy_workflow_path_is_kept(tmp_path, monkeypatch):
    """Refs #9239 AC3."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/repo",
                "paths": {"workflow": "workflows/issuesmith.yml"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    cfg = load_config()
    assert cfg.paths.workflow == cfg_path.parent / "workflows/issuesmith.yml"


def test_line_configs_missing_file_raises(tmp_path, monkeypatch):
    """Refs #9890 AC9 — line_configs paths must exist when the runner config is loaded."""
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repo": "example/host",
                "line_configs": {"lane": "missing-lane.yaml"},
                "phases": [
                    {
                        "name": "design",
                        "role": "design",
                        "entry_step": "design",
                        "handler": "design",
                    }
                ],
                "steps": {"design": {"module": "issuesmith.lines.develop.design"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match="lane") as exc_info:
        load_config(cfg_path)
    assert "line_configs" in str(exc_info.value)


def test_config_show_formats_config_error(tmp_path, monkeypatch, capsys):
    """Refs sumipan/issuesmith#8128 — config show prints error[CONFIG_ERROR] without traceback."""
    from issuesmith import cli

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text("repo: [\n", encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["config", "show"])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert lines[0].startswith("error[CONFIG_ERROR]:")
    assert any(ln.startswith("hint:") for ln in lines)
