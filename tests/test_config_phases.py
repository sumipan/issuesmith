"""phases: config derivation — declaration required, custom applies, engine resolve unchanged."""

from __future__ import annotations

import argparse

import pytest
import yaml

from issuesmith.config import ConfigError, get_config, load_config, reset_config_cache
from tests.conftest import NEXUS_TEST_PHASES


@pytest.fixture(autouse=True)
def _clear_config_cache():
    reset_config_cache()
    yield
    reset_config_cache()


_DEFAULT_PHASE_NAMES = ("draft", "sub", "develop", "merge")
_DEFAULT_PHASE_ROLE = {
    "draft": "design",
    "sub": "implementation",
    "develop": "implementation",
    "merge": "implementation",
}
_DEFAULT_ENTRY_STEPS = {
    "draft": "b1",
    "sub": "sub-ready",
    "develop": "cp2",
    "merge": "m2",
}


def _write_config(tmp_path, monkeypatch, payload: dict) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _subparser_option_choices(
    parser: argparse.ArgumentParser, command: str, option: str
) -> list[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            sub = action.choices[command]
            for a in sub._actions:
                if option in getattr(a, "option_strings", ()):
                    return list(a.choices)
    raise AssertionError(f"{command} {option} choices not found")


@pytest.mark.no_auto_phases
def test_missing_phases_raises_config_error(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app"})
    with pytest.raises(ConfigError, match="phases must be declared"):
        load_config()


@pytest.mark.no_auto_phases
def test_default_phase_name_omits_handler_raises(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": [{"name": "draft", "role": "design", "entry_step": "b1"}],
        },
    )
    with pytest.raises(ConfigError, match=r"phases\[0\]\.handler is required"):
        load_config()






def test_default_phases_match_nexus_fixture_when_declared(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"repo": "example/app", "phases": NEXUS_TEST_PHASES})
    cfg = load_config()

    assert tuple(p.name for p in cfg.phases) == _DEFAULT_PHASE_NAMES
    assert {p.name: p.role for p in cfg.phases} == _DEFAULT_PHASE_ROLE

    import issuesmith.queue as queue
    import issuesmith.queue_store as queue_store

    assert queue_store.PHASES == _DEFAULT_PHASE_NAMES
    assert queue.PHASE_ROLE == _DEFAULT_PHASE_ROLE
    assert _subparser_option_choices(queue.build_parser(), "enqueue", "--phase") == list(
        _DEFAULT_PHASE_NAMES
    )
    assert {
        p.name: p.entry_step for p in get_config().phases
    } == _DEFAULT_ENTRY_STEPS








def test_new_phase_keys_loaded_with_defaults(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": [
                {
                    "name": "draft",
                    "role": "design",
                    "entry_step": "b1",
                    "handler": "brushup",
                    "advance_when": ["deps_terminal"],
                }
            ],
            "steps": {
                "p1": {
                    "input_kind": "worktree",
                    "requires": ["external_leak"],
                    "andon_when": ["external_leak.target_unknown"],
                    "accepts": [],
                }
            },
        },
    )
    cfg = load_config()
    ph = cfg.phases[0]
    assert ph.excludes == ()
    assert ph.writes_files is True
    assert ph.advance_when == ("deps_terminal",)
    assert cfg.terminal_without_merge == ()
    step = cfg.steps["p1"]
    assert step.accepts == ()
    assert step.andon_when == ("external_leak.target_unknown",)


# ---------------------------------------------------------------------------
# phases[].steps and label_write_guard (#4807)
# ---------------------------------------------------------------------------






def test_steps_must_be_a_list(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {
        "repo": "example/app",
        "phases": [{
            "name": "draft",
            "role": "design",
            "entry_step": "b1",
            "handler": "brushup",
            "steps": "b1",
            "advance_when": ["deps_terminal"],
        }],
    })
    with pytest.raises(ValueError, match="steps"):
        load_config()




def test_duplicate_implicit_entry_step_is_config_error(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {
        "repo": "example/app",
        "phases": [
            {
                "name": "draft",
                "role": "design",
                "entry_step": "b1",
                "handler": "brushup",
                "advance_when": ["deps_terminal"],
            },
            {
                "name": "develop",
                "role": "implementation",
                "entry_step": "b1",
                "handler": "impl",
                "advance_when": ["deps_terminal"],
            },
        ],
    })
    with pytest.raises(ConfigError):
        load_config()




@pytest.mark.parametrize("mode", ["warn", "enforce"])
def test_label_write_guard_accepts_known_modes(tmp_path, monkeypatch, mode):
    _write_config(
        tmp_path,
        monkeypatch,
        {"repo": "example/app", "phases": NEXUS_TEST_PHASES, "label_write_guard": mode},
    )
    assert load_config().label_write_guard == mode


@pytest.mark.parametrize("mode", ["off", "Enforce", True, 1])
def test_label_write_guard_rejects_other_values(tmp_path, monkeypatch, mode):
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": NEXUS_TEST_PHASES,
            "label_write_guard": mode,
        },
    )
    with pytest.raises(ConfigError, match="label_write_guard"):
        load_config()


@pytest.mark.no_auto_phases
def test_advance_when_report_ok(tmp_path, monkeypatch):
    from issuesmith.ops.doctor import advance_when_report

    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": [
                {
                    "name": "draft",
                    "role": "design",
                    "entry_step": "b1",
                    "handler": "brushup",
                    "advance_when": ["deps_terminal"],
                }
            ],
        },
    )
    cfg = load_config()
    assert advance_when_report(cfg.phases) == "advance_when: ok"


@pytest.mark.no_auto_phases
def test_phase_repos_parsed(tmp_path, monkeypatch):
    """refs sumipan/nexus#8223."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "supported_repos": ["owner/lib-a"],
            "phases": [
                {
                    "name": "draft",
                    "role": "design",
                    "entry_step": "b1",
                    "handler": "brushup",
                    "repos": ["owner/lib-a"],
                    "advance_when": ["deps_terminal"],
                },
                {
                    "name": "develop",
                    "role": "implementation",
                    "entry_step": "cp2",
                    "handler": "impl",
                    "advance_when": ["deps_terminal"],
                },
            ],
        },
    )
    load_config()
    assert get_config().phase("draft").repos == ("owner/lib-a",)
    assert get_config().phase("develop").repos == ()


@pytest.mark.no_auto_phases
def test_phase_repos_unknown_repo_is_config_error(tmp_path, monkeypatch):
    """refs sumipan/nexus#8223."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "supported_repos": ["owner/lib-a"],
            "phases": [
                {
                    "name": "draft",
                    "role": "design",
                    "entry_step": "b1",
                    "handler": "brushup",
                    "repos": ["owner/unknown"],
                    "advance_when": ["deps_terminal"],
                },
            ],
        },
    )
    with pytest.raises(ConfigError, match="owner/unknown"):
        load_config()


@pytest.mark.no_auto_phases
def test_advance_when_report_external_unresolved(tmp_path, monkeypatch):
    from issuesmith.ops.doctor import advance_when_report

    mod_name = "mypkg_preds_report"
    (tmp_path / f"{mod_name}.py").write_text("pass\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    ref = f"{mod_name}:nope"
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": [
                {
                    "name": "draft",
                    "role": "design",
                    "entry_step": "b1",
                    "handler": "brushup",
                    "advance_when": [ref],
                }
            ],
        },
    )
    cfg = load_config()
    report = advance_when_report(cfg.phases)
    assert report.startswith("advance_when:")
    assert ref in report


_MINIMAL_PHASES = [
    {"name": "draft", "role": "design", "entry_step": "b1", "handler": "brushup"},
]


def _s1_step(**extra: object) -> dict[str, object]:
    base: dict[str, object] = {
        "module": "issuesmith.steps.foo",
        "input_kind": "worktree",
        "requires": ["lint"],
    }
    base.update(extra)
    return base


def test_andon_when_without_dot_raises(tmp_path, monkeypatch) -> None:
    """Refs #9825 AC4 — andon_when values need a rule-id prefix."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": _MINIMAL_PHASES,
            "steps": {"s1": _s1_step(andon_when=["flaky"])},
        },
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    exc = exc_info.value
    assert exc.code == "CONFIG_ERROR"
    assert "steps.s1.andon_when" in exc.message


def test_andon_when_foreign_prefix_rejected_without_external_gate(
    tmp_path, monkeypatch
) -> None:
    """Refs #9825 AC5 — rule prefix must match declared gates unless an external ref exists."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": _MINIMAL_PHASES,
            "steps": {"s1": _s1_step(andon_when=["external_leak.secret_pattern"])},
        },
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    assert "lint" in (exc_info.value.hint or "")


@pytest.mark.parametrize("field", ["requires", "recheck", "accepts"])
def test_andon_when_foreign_prefix_allowed_with_external_gate(
    tmp_path, monkeypatch, field: str
) -> None:
    """Refs #9825 AC5 — external gate on the step allows arbitrary rule prefixes."""
    step = _s1_step(andon_when=["external_leak.secret_pattern"])
    if field == "requires":
        step["requires"] = ["lint", "external_leak"]
    elif field == "recheck":
        step["recheck"] = ["external_leak"]
    else:
        step["accepts"] = ["external_leak"]
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": _MINIMAL_PHASES,
            "steps": {"s1": step},
        },
    )
    load_config()


def test_andon_when_without_gates_raises(tmp_path, monkeypatch) -> None:
    """Refs #9825 AC6 — andon_when on a gateless step is rejected."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": _MINIMAL_PHASES,
            "steps": {
                "s1": {
                    "module": "issuesmith.steps.foo",
                    "andon_when": ["lint.command_failure"],
                }
            },
        },
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config()
    assert "the step declares no gates" in (exc_info.value.hint or "")


@pytest.mark.parametrize(
    ("requires", "andon_when"),
    [
        (["pr_scope"], ["pr_diff_scope.out_of_scope", "derived_allow.test_weakened"]),
        (["publish_diff"], ["design_lint.version_line_in_diff"]),
    ],
)
def test_andon_when_accepts_gate_specific_rule_prefixes(
    tmp_path, monkeypatch, requires: list[str], andon_when: list[str]
) -> None:
    """Refs #9825 AC7 — rule ids may use non-id gate rule prefixes."""
    _write_config(
        tmp_path,
        monkeypatch,
        {
            "repo": "example/app",
            "phases": _MINIMAL_PHASES,
            "steps": {
                "s1": {
                    "module": "issuesmith.steps.foo",
                    "input_kind": "issue" if requires == ["publish_diff"] else "worktree",
                    "requires": requires,
                    "andon_when": andon_when,
                }
            },
        },
    )
    load_config()


def test_andon_when_custom_prefix_needs_external_gate(tmp_path, monkeypatch) -> None:
    """Refs #9825 AC8 — custom andon prefix allowed when an external gate is declared."""
    base = {
        "repo": "example/app",
        "phases": _MINIMAL_PHASES,
        "steps": {
            "s1": {
                "module": "issuesmith.steps.foo",
                "input_kind": "issue",
                "requires": ["deps"],
                "andon_when": ["custom.rule"],
            }
        },
    }
    _write_config(tmp_path, monkeypatch, base)
    with pytest.raises(ConfigError):
        load_config()

    base["steps"]["s1"]["requires"] = ["deps", "mypkg.mod:GATE"]
    _write_config(tmp_path, monkeypatch, base)
    load_config()
