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
            }
        },
    )
    d = cfg.andon.diagnose
    assert (d.enabled, d.step, d.handler, d.reuse_days) == (True, "dx", "hx", 3)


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
        ({"a": {"module": "m", "check_of": "missing"}}, "steps.a.check_of"),
        ({"a": {"module": "m", "check_of": "a"}}, "steps.a.check_of"),
    ],
    ids=["check_of_missing", "check_of_self"],
)
def test_steps_cross_references_are_validated(
    tmp_path: Path, steps: dict[str, Any], needle: str
) -> None:
    _rejects(tmp_path, needle, steps=steps)


def test_steps_valid_cross_references_load(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={
            "a": {"module": "m", "check_of": "b"},
            "b": {"module": "m2"},
        },
    )
    assert cfg.steps["a"].check_of == "b"


def test_repair_without_check_of_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, steps={"a": {"module": "m", "repair": {"max": 2}}})
    assert "steps.a.repair" in str(exc.value)
    assert "check_of" in str(exc.value)


def test_repair_with_check_of_loads(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={
            "a": {"module": "m", "check_of": "b", "repair": {"max": 4}},
            "b": {"module": "m2"},
        },
    )
    assert cfg.steps["a"].repair.max == 4


_REMOVED_KEYS = [
    ("steps.s.redo_on_conflict", {"steps": {"s": {"module": "m", "redo_on_conflict": "x"}}}),
    ("steps.s.andon_when", {"steps": {"s": {"module": "m", "andon_when": ["scope.x"]}}}),
    (
        "steps.s.repair.push",
        {"steps": {"s": {"module": "m", "check_of": "t", "repair": {"push": True}}, "t": {"module": "m"}}},
    ),
    ("paths.night_state", {"paths": {"night_state": "x.json"}}),
    ("milestone_chain.mode", {"milestone_chain": {"mode": "auto"}}),
    ("andon.diagnose.on_proposal", {"andon": {"diagnose": {"on_proposal": "a:b"}}}),
]


@pytest.mark.parametrize(
    ("key_path", "sections"), _REMOVED_KEYS, ids=[k for k, _ in _REMOVED_KEYS]
)
def test_removed_key_is_an_unknown_key(
    tmp_path: Path, key_path: str, sections: dict[str, Any]
) -> None:
    _rejects(tmp_path, key_path, code="CONFIG_UNKNOWN_KEY", **sections)


def test_step_without_module_and_check_of_is_rejected(tmp_path: Path) -> None:
    err = _rejects(
        tmp_path, "steps.s", code="CONFIG_ERROR", steps={"s": {"requires": []}}
    )
    assert "neither module nor check_of" in err.message
    assert err.hint
    assert "steps.s.module" in err.hint


def test_step_with_empty_module_and_no_check_of_is_rejected(tmp_path: Path) -> None:
    _rejects(tmp_path, "steps.s", code="CONFIG_ERROR", steps={"s": {"module": ""}})


def test_step_with_check_of_and_no_module_loads(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={"s": {"check_of": "t", "requires": ["scope_breadth"]}, "t": {"module": "m"}},
    )
    assert cfg.steps["s"].module == ""
    assert cfg.steps["s"].check_of == "t"


def test_step_requiring_removed_scope_gate_is_rejected(tmp_path: Path) -> None:
    _rejects(
        tmp_path,
        "unknown gate id 'scope'",
        code="CONFIG_UNKNOWN_GATE",
        steps={"s": {"check_of": "t", "requires": ["scope"]}, "t": {"module": "m"}},
    )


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


def test_phases_duplicate_name_is_rejected(tmp_path: Path) -> None:
    phases = [
        _phase(name="a", entry_step="s1"),
        _phase(name="a", entry_step="s2"),
    ]
    _phases_error(tmp_path, phases, "phases")


def test_phases_valid_optional_fields_load(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        steps={"implement": {"module": "m"}, "extra": {"module": "m"}},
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
    if place == "cause_targets":
        return "metrics.cause_targets", {"metrics": {"cause_targets": {rule: "t"}}}
    return (
        "andon.auto_answer['r'].match.rule_id",
        {"andon": {"auto_answer": [{"name": "r", "match": {"rule_id": rule}, "action": "a"}]}},
    )


_PLACES = ["cause_targets", "auto_answer"]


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
            steps={"s1": {"module": "m", "requires": ["pr_scope"]}},
            metrics={"cause_targets": {"step_verify.x": "t"}},
            andon={
                "auto_answer": [
                    {"name": "r", "match": {"rule_id": "ac_format.x"}, "action": "a"}
                ]
            },
        )
    assert cfg.steps["s1"].requires == ("pr_scope",)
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


# 9. string-typed keys and metrics.done_step ---------------------------------------------

_STEP_REVIEW = {
    "role": "r",
    "template": "t",
    "success_status": "ok",
    "failure_status": "ng",
}


def _step(**over: Any) -> dict[str, Any]:
    return {"implement": {"module": "m", **over}}


_STRING_CASES = [
    ("repo", "repo", {"repo": {"owner": "a"}}, "owner/name"),
    ("repo-num", "repo", {"repo": 3}, "owner/name"),
    ("ns", "label_namespace", {"label_namespace": {"a": "b"}}, "label namespace"),
    ("supported", "supported_repos[1]", {"supported_repos": ["o/a", {"a": 1}]}, "owner/name"),
    ("paths-map", "paths.metrics", {"paths": {"metrics": {"a": 1}}}, "a path"),
    ("paths-num", "paths.metrics", {"paths": {"metrics": 3}}, "a path"),
    ("paths-conc", "paths.concurrency", {"paths": {"concurrency": [1]}}, "a path"),
    ("engine", "engines.design.heavy[0][0]", {"engines": {"design": {"heavy": [[{"a": 1}, "m"]]}}}, "engine name"),
    ("model", "engines.design.light[0][1]", {"engines": {"design": {"heavy": [["c", "m"]], "light": [["c", 3]]}}}, "model name"),
    ("pre", "phases[0].preconditions[0]", {"phases": [_phase(preconditions=[{"a": 1}])]}, "a label"),
    ("excl", "phases[0].excludes[0]", {"phases": [_phase(excludes=[3])]}, "a label"),
    ("adv", "phases[0].advance_when[0]", {"phases": [_phase(advance_when=[0])]}, "a label"),
    ("pname", "phases[0].name", {"phases": [_phase(name={"a": 1})]}, "a phase name"),
    ("prole", "phases[0].role", {"phases": [_phase(role=3)]}, "a role name"),
    ("pentry", "phases[0].entry_step", {"phases": [_phase(entry_step=[1])]}, "a step id"),
    ("phandler", "phases[0].handler", {"phases": [_phase(handler={"a": 1})]}, "a handler name"),
    ("prepos", "phases[0].repos[0]", {"phases": [_phase(repos=[3])]}, "owner/name"),
    ("psteps", "phases[0].steps[1]", {"phases": [_phase(steps=["implement", 0])]}, "a step id"),
    ("terminal", "terminal_labels[0]", {"terminal_labels": [{"a": "b"}]}, "a label"),
    ("done", "metrics.done_step", {"metrics": {"done_step": 3}}, "a step id"),
    ("cause-v", "metrics.cause_targets.k", {"metrics": {"cause_targets": {"k": {"a": 1}}}}, "a step id"),
    ("cause-k", "metrics.cause_targets.3", {"metrics": {"cause_targets": {3: "x"}}}, "a rule id"),
    ("module", "steps.implement.module", {"steps": _step(module=3)}, "a module path"),
    ("template", "steps.implement.template", {"steps": _step(template=3)}, "a template name"),
    ("input_kind", "steps.implement.input_kind", {"steps": _step(input_kind=3)}, "one of"),
    ("requires", "steps.implement.requires[0]", {"steps": _step(requires=[3])}, "a gate id"),
    ("recheck", "steps.implement.recheck[0]", {"steps": _step(recheck=[{"a": 1}])}, "a gate id"),
    ("accepts", "steps.implement.accepts[0]", {"steps": _step(accepts=[3])}, "a gate id"),
    ("verify", "steps.implement.verify", {"steps": _step(verify=3)}, "design_doc"),
    ("rev-role", "steps.implement.review.role", {"steps": _step(review={**_STEP_REVIEW, "role": 3})}, "a role name"),
    ("rev-tpl", "steps.implement.review.template", {"steps": _step(review={**_STEP_REVIEW, "template": 3})}, "a template name"),
    ("rev-ok", "steps.implement.review.success_status", {"steps": _step(review={**_STEP_REVIEW, "success_status": 3})}, "a status string"),
    ("rev-ng", "steps.implement.review.failure_status", {"steps": _step(review={**_STEP_REVIEW, "failure_status": {"a": 1}})}, "a status string"),
    ("tier", "steps.implement.tier.kind", {"steps": _step(tier={"kind": 3})}, "design_doc or pr_diff"),
]


@pytest.mark.parametrize(
    ("key_path", "sections", "expected"),
    [pytest.param(p, s, e, id=i) for i, p, s, e in _STRING_CASES],
)
def test_non_string_value_is_rejected(
    tmp_path: Path, key_path: str, sections: dict[str, Any], expected: str
) -> None:
    err = _rejects(tmp_path, f"{key_path} must be a string", code="CONFIG_ERROR", **sections)
    assert expected in (err.hint or "")


def test_unquoted_model_hint_says_to_quote(tmp_path: Path) -> None:
    err = _rejects(
        tmp_path,
        "engines.design.heavy[0][1] must be a string, got float",
        engines={"design": {"heavy": [["claude", 4.7]]}},
    )
    assert 'quote numbers, e.g. "4.7"' in (err.hint or "")


def test_null_and_missing_string_keys_keep_old_result(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        label_namespace=None,
        paths={"metrics": None},
        terminal_labels=None,
        metrics={"done_step": None},
        steps={"implement": {"module": None, "check_of": "other", "template": None}, "other": {"module": "m"}},
        phases=[_phase(repos=[None, ""], steps=[None, "implement", ""])],
    )
    assert cfg.label_namespace == "issuesmith"
    assert cfg.terminal_labels == ()
    assert cfg.metrics.done_step is None
    assert cfg.steps["implement"].module == ""
    assert cfg.phases[0].repos == ()
    assert cfg.phases[0].steps == ("implement",)
    _rejects(tmp_path, "must set repo", repo=None)


def test_done_step_unknown_with_close_match(tmp_path: Path) -> None:
    err = _rejects(
        tmp_path,
        "metrics.done_step references unknown step 'mrege'",
        code="CONFIG_ERROR",
        steps={"merge": {"module": "m"}},
        metrics={"done_step": "mrege"},
    )
    assert "merge" in (err.hint or "")


def test_done_step_unknown_without_close_match_lists_steps(tmp_path: Path) -> None:
    err = _rejects(
        tmp_path,
        "metrics.done_step references unknown step 'zzzzzz'",
        steps={"merge": {"module": "m"}},
        metrics={"done_step": "zzzzzz"},
    )
    assert "known steps:" in (err.hint or "")
    assert "implement" in (err.hint or "")
    assert "merge" in (err.hint or "")


def test_done_step_may_name_a_phase_only_step(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        phases=[_phase(entry_step="ship", steps=_DROP)],
        metrics={"done_step": "ship"},
    )
    assert cfg.metrics.done_step == "ship"
    assert "ship" not in cfg.steps


def test_done_step_list_loads_as_tuple(tmp_path: Path) -> None:
    cfg = _load(tmp_path, steps={"merge": {"module": "m"}}, metrics={"done_step": [" merge ", "finish"]})
    assert cfg.metrics.done_step == ("merge", "finish")
    assert cfg.metrics.done_steps == ("merge", "finish")


def test_done_steps_of_string_and_unset(tmp_path: Path) -> None:
    assert _load(tmp_path, steps={"merge": {"module": "m"}}, metrics={"done_step": "merge"}).metrics.done_steps == ("merge",)
    assert _load(tmp_path).metrics.done_steps == ()


@pytest.mark.parametrize(
    ("value", "needle"),
    [
        ({"a": 1}, "metrics.done_step must be a string"),
        ([], "metrics.done_step must be a non-empty list"),
        (["merge", 3], "metrics.done_step[1] must be a string"),
        (["merge", "  "], "metrics.done_step[1] must not be blank"),
    ],
)
def test_done_step_bad_shapes_are_rejected(tmp_path: Path, value: Any, needle: str) -> None:
    err = _rejects(
        tmp_path,
        needle,
        code="CONFIG_ERROR",
        steps={"merge": {"module": "m"}},
        metrics={"done_step": value},
    )
    assert err.hint


def test_done_step_list_needs_one_known_step(tmp_path: Path) -> None:
    cfg = _load(tmp_path, steps={"merge": {"module": "m"}}, metrics={"done_step": ["old-name", "merge"]})
    assert cfg.metrics.done_step == ("old-name", "merge")
    err = _rejects(
        tmp_path,
        "metrics.done_step lists no known step: mrege, old",
        code="CONFIG_ERROR",
        steps={"merge": {"module": "m"}},
        metrics={"done_step": ["mrege", "old"]},
    )
    assert "did you mean: merge" in (err.hint or "")
    assert "former step names" in (err.hint or "")


def test_done_step_unset_loads(tmp_path: Path) -> None:
    assert _load(tmp_path).metrics.done_step is None


_BUNDLED = (
    Path(__file__).resolve().parent.parent
    / "src/issuesmith/lines/develop/files/issuesmith.yaml"
)


def _bundled_copy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "issuesmith.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_bundled_develop_config_loads(tmp_path: Path) -> None:
    cfg = load_config(_bundled_copy(tmp_path, _BUNDLED.read_text(encoding="utf-8")))
    assert cfg.phases[2].steps == ("prepare", "implement", "verify", "review", "merge")


def test_phase_step_typo_is_rejected_with_declared_steps(tmp_path: Path) -> None:
    text = _BUNDLED.read_text(encoding="utf-8")
    declared = list(
        load_config(_bundled_copy(tmp_path, text)).steps
    )
    broken = text.replace(
        "steps: [prepare, implement, verify, review, merge]",
        "steps: [prepare, implment, verify, review, merge]",
    )
    assert broken != text
    with pytest.raises(ConfigError) as exc:
        load_config(_bundled_copy(tmp_path, broken))
    err = exc.value
    assert err.code == "CONFIG_ERROR"
    assert "phases[2].steps[1]" in str(err)
    assert "implment" in str(err)
    for name in declared:
        assert name in (err.hint or "")


def test_phase_without_steps_loads_with_undeclared_entry_step(tmp_path: Path) -> None:
    cfg = _load(tmp_path, phases=[_phase(entry_step="ship", steps=_DROP)])
    assert cfg.phases[0].entry_step == "ship"
    assert "ship" not in cfg.steps


def test_phase_step_with_no_declared_steps_hint_says_so(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, phases=[_phase(steps=["implement"])])
    assert "phases[0].steps[0]" in str(exc.value)
    assert "no steps are declared" in (exc.value.hint or "")


def test_paths_lanes_is_an_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, paths={"lanes": "x.yaml"})
    assert err.value.code == "CONFIG_UNKNOWN_KEY"
    assert "paths.lanes" in err.value.message
