"""Validation of ``issuesmith.yaml`` sections through ``load_config``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from issuesmith.config import ConfigError, load_config

_PHASE = {"name": "p", "role": "implementation", "entry_step": "implement", "handler": "develop"}


def _write(tmp_path: Path, **sections: Any) -> Path:
    data: dict[str, Any] = {
        "repo": "o/a",
        "supported_repos": ["o/a", "o/b"],
        "phases": [dict(_PHASE)],
    }
    data.update(sections)
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _load(tmp_path: Path, **sections: Any):
    return load_config(_write(tmp_path, **sections))


def _phase(**over: Any) -> dict[str, Any]:
    out = dict(_PHASE)
    out.update(over)
    return {k: v for k, v in out.items() if v is not _DROP}


_DROP = object()


def _rejects(tmp_path: Path, needle: str, *, code: str | None = None, **sections: Any) -> ConfigError:
    with pytest.raises(ConfigError) as info:
        _load(tmp_path, **sections)
    assert needle in info.value.message
    if code is not None:
        assert info.value.code == code
    return info.value


def test_top_level_version_section_is_rejected(tmp_path: Path) -> None:
    _rejects(
        tmp_path,
        "issuesmith.yaml.version",
        code="CONFIG_UNKNOWN_KEY",
        version={"policy": "none"},
    )


# 1. andon.diagnose ---------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("enabled", "yes"),
        ("enabled", 1),
        ("step", 3),
        ("step", "  "),
        ("handler", ["x"]),
        ("handler", ""),
        ("reuse_days", "7"),
        ("reuse_days", True),
        ("reuse_days", 0),
        ("role", 1),
        ("role", " "),
        ("on_proposal", 5),
        ("on_proposal", ""),
        ("on_proposal", "no_colon"),
        ("on_proposal", "a:b:c"),
        ("on_proposal", ":func"),
        ("on_proposal", "mod:"),
    ],
)
def test_andon_diagnose_rejects_wrong_value_naming_key(
    tmp_path: Path, key: str, value: Any
) -> None:
    _rejects(tmp_path, f"andon.diagnose.{key}", andon={"diagnose": {key: value}})


def test_andon_diagnose_rejects_non_mapping(tmp_path: Path) -> None:
    _rejects(tmp_path, "andon.diagnose", andon={"diagnose": ["enabled"]})


def test_andon_diagnose_accepts_valid_values(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        andon={
            "diagnose": {
                "enabled": True,
                "step": "dx",
                "handler": "hx",
                "reuse_days": 3,
                "role": "design",
                "on_proposal": "pkg.mod:hook",
            }
        },
    )
    d = cfg.andon.diagnose
    assert (d.enabled, d.step, d.handler, d.reuse_days, d.on_proposal) == (
        True, "dx", "hx", 3, "pkg.mod:hook",
    )


def test_andon_diagnose_rejects_unknown_key(tmp_path: Path) -> None:
    _rejects(
        tmp_path,
        "andon.diagnose.bogus",
        code="CONFIG_UNKNOWN_KEY",
        andon={"diagnose": {"bogus": 1}},
    )


# 2. steps ------------------------------------------------------------------


@pytest.mark.parametrize("field", ["requires", "recheck", "accepts"])
def test_steps_unknown_gate_id_is_rejected(tmp_path: Path, field: str) -> None:
    _rejects(
        tmp_path,
        f"steps.s1.{field}",
        code="CONFIG_UNKNOWN_GATE",
        steps={"s1": {"module": "m", field: ["no_such_gate"]}},
    )


def test_steps_external_gate_id_is_accepted(tmp_path: Path) -> None:
    cfg = _load(tmp_path, steps={"s1": {"module": "m", "requires": ["pkg.mod:gate"]}})
    assert cfg.steps["s1"].requires == ("pkg.mod:gate",)


@pytest.mark.parametrize(
    ("steps", "needle"),
    [
        ({"a": {"module": "m", "redo_on_conflict": "missing"}}, "steps.a.redo_on_conflict"),
        ({"a": {"module": "m", "redo_on_conflict": "a"}}, "steps.a.redo_on_conflict"),
        (
            {"a": {"module": "m", "redo_on_conflict": "b"}, "b": {"template": "t"}},
            "steps.a.redo_on_conflict",
        ),
        ({"a": {"module": "m", "check_of": "missing"}}, "steps.a.check_of"),
        ({"a": {"module": "m", "check_of": "a"}}, "steps.a.check_of"),
    ],
    ids=[
        "redo_missing",
        "redo_self",
        "redo_target_without_module",
        "check_of_missing",
        "check_of_self",
    ],
)
def test_steps_cross_references_are_validated(
    tmp_path: Path, steps: dict[str, Any], needle: str
) -> None:
    _rejects(tmp_path, needle, steps=steps)


def test_steps_valid_cross_references_load(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={
            "a": {"module": "m", "redo_on_conflict": "b", "check_of": "b"},
            "b": {"module": "m2"},
        },
    )
    assert cfg.steps["a"].redo_on_conflict == "b"
    assert cfg.steps["a"].check_of == "b"


@pytest.mark.parametrize(
    "step",
    [
        {"module": "m", "requires": ["scope"], "andon_when": ["lint.x"]},
        {"module": "m", "andon_when": ["scope.x"]},
    ],
    ids=["prefix_not_reported_by_gates", "step_without_gates"],
)
def test_steps_andon_when_prefix_must_match_a_gate(
    tmp_path: Path, step: dict[str, Any]
) -> None:
    _rejects(tmp_path, "steps.s1.andon_when", steps={"s1": step})


@pytest.mark.parametrize("rule", ["noprefix", ".name", "scope.", "scope"])
def test_steps_andon_when_requires_prefix_dot_name(tmp_path: Path, rule: str) -> None:
    _rejects(
        tmp_path,
        "steps.s1.andon_when",
        steps={"s1": {"module": "m", "requires": ["scope"], "andon_when": [rule]}},
    )


def test_steps_andon_when_matching_prefix_is_accepted(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={"s1": {"module": "m", "requires": ["scope"], "andon_when": ["scope.x"]}},
    )
    assert cfg.steps["s1"].andon_when == ("scope.x",)


def test_steps_andon_when_with_external_gate_accepts_any_well_formed_rule(
    tmp_path: Path,
) -> None:
    cfg = _load(
        tmp_path,
        steps={
            "s1": {
                "module": "m",
                "requires": ["scope", "pkg.mod:gate"],
                "andon_when": ["anything.goes"],
            }
        },
    )
    assert cfg.steps["s1"].andon_when == ("anything.goes",)


# 3. observe.workflows ------------------------------------------------------


@pytest.mark.parametrize(
    ("workflows", "needle"),
    [
        ({"name": "w"}, "observe.workflows"),
        ("w", "observe.workflows"),
        (["w"], "observe.workflows[0]"),
        ([{"label_namespace": "x"}], "observe.workflows[0].name"),
        ([{"name": ""}], "observe.workflows[0].name"),
        ([{"name": "  "}], "observe.workflows[0].name"),
        ([{"name": 5}], "observe.workflows[0].name"),
        ([{"name": "w"}, {"name": "w"}], "observe.workflows"),
        ([{"name": "w", "label_namespace": 3}], "observe.workflows[0].label_namespace"),
        ([{"name": "w", "label_namespace": ["a"]}], "observe.workflows[0].label_namespace"),
    ],
)
def test_observe_workflows_rejects_malformed_values(
    tmp_path: Path, workflows: Any, needle: str
) -> None:
    _rejects(tmp_path, needle, observe={"workflows": workflows})


def test_observe_workflows_skips_own_namespace_and_defaults_label_namespace(
    tmp_path: Path,
) -> None:
    cfg = _load(
        tmp_path,
        label_namespace="mine",
        observe={
            "workflows": [
                {"name": "mine"},
                {"name": "other"},
                {"name": "named", "label_namespace": " ns "},
            ]
        },
    )
    got = [(w.name, w.label_namespace) for w in cfg.observe.workflows]
    assert got == [("other", "other"), ("named", "ns")]


# 5. observe.main_health ----------------------------------------------------


def _health(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"worktree": "wt", "command": "pytest -q"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not _DROP}


@pytest.mark.parametrize(
    ("section", "needle"),
    [
        (["worktree"], "observe.main_health"),
        ("pytest", "observe.main_health"),
        (_health(worktree=_DROP), "observe.main_health.worktree"),
        (_health(worktree=""), "observe.main_health.worktree"),
        (_health(command=_DROP), "observe.main_health.command"),
        (_health(command=""), "observe.main_health.command"),
        (_health(command=[]), "observe.main_health.command"),
        (_health(command=7), "observe.main_health.command"),
        (_health(halt_on_red="yes"), "observe.main_health.halt_on_red"),
        (_health(halt_on_red=1), "observe.main_health.halt_on_red"),
        (_health(timeout_seconds="soon"), "observe.main_health.timeout_seconds"),
        (_health(timeout_seconds=1.5), "observe.main_health.timeout_seconds"),
        (_health(timeout_seconds=True), "observe.main_health.timeout_seconds"),
    ],
)
def test_main_health_rejects_malformed_values(
    tmp_path: Path, section: Any, needle: str
) -> None:
    _rejects(tmp_path, needle, observe={"main_health": section})


@pytest.mark.xfail(
    strict=True,
    reason="gap: _as_int accepts negative values and nothing checks the sign of "
    "observe.main_health.timeout_seconds",
)
def test_main_health_rejects_negative_timeout(tmp_path: Path) -> None:
    _rejects(
        tmp_path,
        "observe.main_health.timeout_seconds",
        observe={"main_health": _health(timeout_seconds=-5)},
    )


def test_main_health_valid_section_resolves_relative_worktree(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        observe={
            "main_health": _health(
                command=["pytest", "-q"], halt_on_red=False, timeout_seconds=60
            )
        },
    )
    mh = cfg.observe.main_health
    assert mh is not None
    assert mh.worktree == tmp_path.resolve() / "wt"
    assert mh.command == ("pytest", "-q")
    assert mh.halt_on_red is False
    assert mh.timeout_seconds == 60
    assert mh.base_branch == "main"


def test_main_health_string_command_is_split(tmp_path: Path) -> None:
    cfg = _load(tmp_path, observe={"main_health": _health()})
    assert cfg.observe.main_health is not None
    assert cfg.observe.main_health.command == ("pytest", "-q")


# 6. phases -----------------------------------------------------------------


def _phases_error(tmp_path: Path, phases: Any, needle: str) -> None:
    _rejects(tmp_path, needle, phases=phases)


@pytest.mark.parametrize(
    ("phases", "needle"),
    [
        ([_phase(repos=["o/zzz"])], "phases[0].repos"),
        ([_phase(repos="o/a")], "phases[0].repos"),
        ([_phase(name=_DROP)], "phases[0]"),
        ([_phase(role=_DROP)], "phases[0]"),
        ([_phase(entry_step=_DROP)], "phases[0]"),
        ([_phase(handler=_DROP)], "phases[0].handler"),
        ([_phase(handler="  ")], "phases[0].handler"),
        ([_phase(then="ghost")], "phases[0].then"),
        ([_phase(then="p")], "phases[0].then"),
        ([_phase(then=5)], "phases[0].then"),
        ([_phase(steps="implement")], "phases[0].steps"),
        ([_phase(advance_when=["no_such_predicate"])], "phases[0].advance_when"),
        ([_phase(advance_when=["bad ref:x"])], "phases[0].advance_when"),
        ([], "phases"),
        ({"name": "p"}, "phases"),
        ("p", "phases"),
        (["p"], "phases[0]"),
    ],
)
def test_phases_rejects_malformed_values(tmp_path: Path, phases: Any, needle: str) -> None:
    _phases_error(tmp_path, phases, needle)


def test_phases_missing_section_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "issuesmith.yaml"
    path.write_text("repo: o/a\n", encoding="utf-8")
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert "phases" in info.value.message


def test_phases_step_claimed_by_two_phases_is_rejected(tmp_path: Path) -> None:
    phases = [
        _phase(name="a", steps=["implement", "shared"]),
        _phase(name="b", entry_step="other", steps=["shared"]),
    ]
    _phases_error(tmp_path, phases, "'shared'")


@pytest.mark.xfail(
    strict=True,
    reason="gap: _build_phases only checks step ownership, so two phases with the "
    "same name and different steps are accepted",
)
def test_phases_duplicate_name_is_rejected(tmp_path: Path) -> None:
    phases = [
        _phase(name="a", entry_step="s1"),
        _phase(name="a", entry_step="s2"),
    ]
    _phases_error(tmp_path, phases, "phases")


def test_phases_valid_optional_fields_load(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        phases=[
            _phase(name="a", repos=["o/b"], steps=["implement", "extra"], then="b"),
            _phase(
                name="b",
                entry_step="review",
                advance_when=["deps_terminal", "pkg.mod:pred"],
            ),
        ],
    )
    a, b = cfg.phases
    assert a.repos == ("o/b",)
    assert a.steps == ("implement", "extra")
    assert a.then == "b"
    assert b.advance_when == ("deps_terminal", "pkg.mod:pred")


def test_design_phase_rejects_two_design_phases(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        phases=[
            _phase(name="d1", role="design", entry_step="s1"),
            _phase(name="d2", role="design", entry_step="s2"),
        ],
    )
    with pytest.raises(ConfigError) as info:
        cfg.design_phase()
    assert "design" in info.value.message


def test_design_phase_returns_single_design_phase_or_none(tmp_path: Path) -> None:
    assert _load(tmp_path).design_phase() is None
    cfg = _load(tmp_path, phases=[_phase(name="d", role="design")])
    design = cfg.design_phase()
    assert design is not None and design.name == "d"


# 7. _read_yaml -------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["repo: [unclosed\n", "- a\n- b\n", "just text\n", "42\n"],
    ids=["unparsable", "list_top_level", "scalar_text", "scalar_number"],
)
def test_unreadable_or_non_mapping_config_names_the_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / "issuesmith.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(path) in f"{info.value.message} {info.value.hint}"


def test_empty_config_file_is_missing_required_keys(tmp_path: Path) -> None:
    path = tmp_path / "issuesmith.yaml"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert "repo" in info.value.message


# 8. phase_passes_through ---------------------------------------------------


@pytest.fixture
def scoped_cfg(tmp_path: Path):
    return _load(
        tmp_path,
        phases=[
            _phase(name="scoped", repos=["o/a"]),
            _phase(name="open", entry_step="other"),
        ],
    )


@pytest.mark.parametrize(
    ("phase", "repo", "expected"),
    [
        ("scoped", "o/b", True),
        ("scoped", " o/b ", True),
        ("scoped", "o/a", False),
        ("open", "o/b", False),
        ("ghost", "o/b", False),
        ("scoped", "", False),
        ("scoped", "  ", False),
    ],
    ids=[
        "outside_repos",
        "outside_repos_padded",
        "inside_repos",
        "repos_not_set",
        "unknown_phase",
        "empty_repo",
        "blank_repo",
    ],
)
def test_phase_passes_through(scoped_cfg, phase: str, repo: str, expected: bool) -> None:
    assert scoped_cfg.phase_passes_through(phase, repo) is expected


# unknown keys and shapes ---------------------------------------------------


def _unknown(tmp_path: Path, path: str, allowed: str, **sections: Any) -> None:
    err = _rejects(tmp_path, f"unknown key(s) in {path}", code="CONFIG_UNKNOWN_KEY", **sections)
    assert (err.hint or "").startswith("Allowed:")
    assert allowed in (err.hint or "")


def test_main_health_rejects_unknown_key(tmp_path: Path) -> None:
    _unknown(
        tmp_path, "observe.main_health", "timeout_seconds",
        observe={"main_health": _health(bogus=1)},
    )


def test_observe_workflow_rejects_unknown_key(tmp_path: Path) -> None:
    _unknown(
        tmp_path, "observe.workflows[0]", "label_namespace",
        observe={"workflows": [{"name": "w", "bogus": 1}]},
    )


def test_observe_workflow_own_namespace_item_is_also_checked(tmp_path: Path) -> None:
    _unknown(
        tmp_path, "observe.workflows[0]", "label_namespace",
        observe={"workflows": [{"name": "issuesmith", "bogus": 1}]},
    )


def test_andon_auto_answer_rejects_unknown_key(tmp_path: Path) -> None:
    _unknown(
        tmp_path, "andon.auto_answer[0]", "max_per_issue",
        andon={"auto_answer": [{"bogus": 1}]},
    )


@pytest.mark.parametrize("value", [5, "a/b"])
def test_supported_repos_must_be_a_list(tmp_path: Path, value: Any) -> None:
    err = _rejects(tmp_path, "supported_repos", supported_repos=value)
    assert "expected a list" in (err.hint or "")


# legacy rule ids -----------------------------------------------------------

_LEGACY_PAIRS = [
    ("b1_ac_format", "ac_format"),
    ("b1_migration", "migration_plan"),
    ("b1_milestone_subdesign", "milestone_subdesign"),
    ("b1_verify", "step_verify"),
]


def _legacy_sections(place: str, rule: str) -> tuple[str, dict[str, Any]]:
    if place == "andon_when":
        return "steps.s1.andon_when", {"steps": {"s1": {"module": "m", "andon_when": [rule]}}}
    if place == "cause_targets":
        return "metrics.cause_targets", {"metrics": {"cause_targets": {rule: "t"}}}
    return (
        "andon.auto_answer['r'].match.rule_id",
        {"andon": {"auto_answer": [{"name": "r", "match": {"rule_id": rule}, "action": "a"}]}},
    )


_PLACES = ["andon_when", "cause_targets", "auto_answer"]


@pytest.mark.parametrize("place", _PLACES)
@pytest.mark.parametrize(("old", "new"), _LEGACY_PAIRS)
def test_legacy_rule_id_is_rejected(tmp_path: Path, place: str, old: str, new: str) -> None:
    path, sections = _legacy_sections(place, old)
    err = _rejects(tmp_path, path, **sections)
    assert old in err.message
    assert new in (err.hint or "")


@pytest.mark.parametrize("place", _PLACES)
def test_legacy_rule_id_prefix_is_rejected(tmp_path: Path, place: str) -> None:
    path, sections = _legacy_sections(place, "b1_verify.some_rule")
    err = _rejects(tmp_path, path, **sections)
    assert "step_verify.some_rule" in (err.hint or "")


def test_new_rule_ids_load_unchanged_without_warning(tmp_path: Path) -> None:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cfg = _load(
            tmp_path,
            steps={"s1": {"module": "m", "requires": ["scope"], "andon_when": ["scope.x"]}},
            metrics={"cause_targets": {"step_verify.x": "t"}},
            andon={
                "auto_answer": [
                    {"name": "r", "match": {"rule_id": "ac_format.x"}, "action": "a"}
                ]
            },
        )
    assert cfg.steps["s1"].andon_when == ("scope.x",)
    assert cfg.metrics.cause_targets == {"step_verify.x": "t"}
    assert cfg.andon.auto_answer[0].match == {"rule_id": "ac_format.x"}


def test_legacy_rule_id_replacement() -> None:
    from issuesmith.rule_ids import legacy_rule_id_replacement as f

    assert f("b1_verify") == "step_verify"
    assert f("b1_verify.some_rule") == "step_verify.some_rule"
    assert f("b1_verifyx") is None
    assert f("step_verify") is None


def test_non_utf8_config_raises_config_error(tmp_path: Path):
    path = tmp_path / "issuesmith.yaml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(path) in info.value.message
    assert "UTF-8" in info.value.message
    assert info.value.hint
