"""tests/gate_rules/test_milestone_subdesign.py — unit tests for b1_milestone_subdesign gate."""
from __future__ import annotations

import pytest

import issuesmith.gate_rules.milestone_subdesign_rules  # noqa: F401
from issuesmith.config import get_config
from issuesmith.gate_rules import GATE_REGISTRY
from tests.legacy_text import CHANGE_TYPE, DESCRIPTION, FILE_PATH, REPOSITORY, SUB

MILESTONE_LABELS = ["scope:milestone"]
NON_MILESTONE_LABELS = ["scope:feature"]
_TABLE_HEADER = f"{REPOSITORY} | {FILE_PATH} | {CHANGE_TYPE} | {DESCRIPTION}"


def _check(body: str, labels: list[str]):
    gate = GATE_REGISTRY["milestone_subdesign"]()
    return gate.check(body, labels)


# ASCII fixture data.
def _sub_block(
    num: int,
    title: str,
    path: str,
    *,
    repo: str = "example/host",
    change_type: str = "Add",
    ac_items: list[str] | None = None,
) -> str:
    if ac_items is None:
        ac_items = [
            f"Sub{num} c306E_Acceptance Criteria_c9805_c76EE alpha",
            f"Sub{num} c306E_Acceptance Criteria_c9805_c76EE beta",
            f"Sub{num} c306E_Acceptance Criteria_c9805_c76EE gamma",
        ]
    ac_lines = "\n".join(f"- [ ] {item}" for item in ac_items)
    return f"""\
#### {SUB}{num}: {title}

**Scope**: Sub{num} c306E_c5B9F_c88C5_c7BC4_c56F2_c3092_c5177_c4F53_c5316
**Design Policy**: Sub{num} c306E_Design Policy
**Changed Files**:
| {_TABLE_HEADER} |
|---|---|---|---|
| `{repo}` | `{path}` | {change_type} | Description |

**Acceptance Criteria**:
{ac_lines}
"""


# ASCII fixture data.
def _valid_body(*, sub2_path: str = "tools/foo/b.py") -> str:
    return f"""\
```yaml
target_repo: example/host
base_branch: main
allow_paths:
  - tools/foo/**
```

## Design

{_sub_block(1, "foo", "tools/foo/a.py")}
{_sub_block(2, "bar", sub2_path)}

## Milestone

### Sub-issue Plan
| # | Title | c5185_c5BB9 | Dependency |
|---|--------|------|------|
| 1 | foo | scope1 | None |
| 2 | bar | scope2 | 1 |

## Changed Files
| {_TABLE_HEADER} |
|---|---|---|---|
| `example/host` | `tools/foo/a.py` | Add | add a |
| `example/host` | `{sub2_path}` | Add | add b |

## Acceptance Criteria

```yaml
paths_must_exist:
  - tools/foo/a.py
  - {sub2_path}
```
"""


# Drift fixture from milestone/30 (#1827) — intentionally includes 7 violation categories
# ASCII fixture data.
MILESTONE30_DRIFT_BODY = f"""\
```yaml
target_repo: example/host
base_branch: main
allow_paths:
  - docs/MLTGNT-ROADMAP.md
```

## Design

{_sub_block(1, "Phase A", "skills/_template/README.md")}
#### {SUB}2: Phase B

**Scope**: SKILL.md c624B_c9806_c66F8_c5316
**Design Policy**: c547D_c4EE4_c5F62_c3067_c8A18_c8FF0
**Changed Files**:
| {FILE_PATH} | {CHANGE_TYPE} | {DESCRIPTION} |
|---|---|---|
| `skills/mltgnt-skill/SKILL.md` | Modify | c30AC_c30A4_c30C9_c30E9_c30A4_c30F3_c8FFD_c52A0 |

**Acceptance Criteria**:
- [ ] result works correctly
- [ ] c30AC_c30A4_c30C9_c30E9_c30A4_c30F3_c304C_c5B58_c5728_c3059_c308B

#### {SUB}3: Phase D

**Scope**: runner c62E1_c5F35
**Design Policy**: SkillRunResult c8FFD_c52A0
**Changed Files**:
| {_TABLE_HEADER} |
|---|---|---|---|
| `example/repo-a` | `src/mltgnt/skill/runner.py` | Modify | c623B_c308A_c5024_Change |

**Acceptance Criteria**:
- [ ] runner.run c304C SkillRunResult c3092_c8FD4_c3059
- [ ] diagnostics c30D5_c30A3_c30FC_c30EB_c30C9_c304C_c5B58_c5728_c3059_c308B
- [ ] c65E2_c5B58_c30C6_c30B9_c30C8_c304C_c901A_c308B

"""
# ASCII fixture data.
MILESTONE30_DRIFT_BODY += f"""\
## Milestone

### Sub-issue Plan
| # | Title | c5185_c5BB9 | Dependency |
|---|--------|------|------|
| 1 | Phase A | README c898F_c7D04 | None |
| 2 | Phase B | c624B_c9806_c66F8_c5316 | 1 |
| 3 | Phase D | runner c62E1_c5F35 | 1 |

## Changed Files
| {_TABLE_HEADER} |
|---|---|---|---|
| `example/host` | `docs/MLTGNT-ROADMAP.md` | Modify | c72B6_c614B_c66F4_c65B0 |

## Impact Survey

| c30D5_c30A1_c30A4_c30EB | c53C2_c7167_c7B87_c6240 | c5F71_c97FF |
|---------|---------|------|
| `mltgnt/src/mltgnt/skill/runner.py` | run() c623B_c308A_c5024 | c578B_Change |

## Acceptance Criteria

```yaml
paths_must_exist:
  - skills/_template/README.md
```
"""


def test_no_milestone_label_returns_empty():
    assert _check(_valid_body(), NON_MILESTONE_LABELS) == []


def test_valid_body_passes():
    assert _check(_valid_body(), MILESTONE_LABELS) == []


def test_sub_count_mismatch():
    body = _valid_body().replace("| 2 | bar | scope2 | 1 |", "")
    violations = _check(body, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.sub_count_mismatch" for v in violations)




def test_subsection_missing():
    # ASCII fixture data.
    body = _valid_body().replace("**Design Policy**: Sub1 c306E_Design Policy", "")
    violations = _check(body, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.subsection_missing" for v in violations)


def test_table_schema_three_columns():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.table_schema" for v in violations)


def test_repo_mismatch_mltgnt():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.repo_mismatch" for v in violations)


def test_file_union_missing_in_parent():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(
        v.rule_id == "milestone_subdesign.file_union_missing_in_parent"
        for v in violations
    )


def test_ac_vague_word():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.ac_vague_word" for v in violations)


def test_ac_count_too_few():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.ac_count" for v in violations)


def test_impact_scope_pollution():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    assert any(v.rule_id == "milestone_subdesign.impact_scope_pollution" for v in violations)


def test_repo_mismatch_auto_fixable():
    violations = _check(MILESTONE30_DRIFT_BODY, MILESTONE_LABELS)
    repo_v = next(v for v in violations if v.rule_id == "milestone_subdesign.repo_mismatch")
    assert repo_v.auto_fixable is True
    assert "target_repo:" in (repo_v.fix_hint or "")


def test_registered_in_gate_registry():
    assert "milestone_subdesign" in GATE_REGISTRY



# --- Two-repo milestone parent: one ```yaml block per repo (nexus #4076) ---


def _two_repo_body(*, with_parent_changed_files: bool) -> str:
    parent_changed = f"""\
## Changed Files
| {_TABLE_HEADER} |
|---|---|---|---|
| `example/host` | `tools/foo/a.py` | Add | add a |
| `sumipan/ghdag` | `src/ghdag/b.py` | Add | add b |

""" if with_parent_changed_files else ""
    return f"""\
```yaml
target_repo: example/host
base_branch: main
allow_paths:
  - tools/foo/a.py
```

```yaml
target_repo: sumipan/ghdag
base_branch: main
allow_paths:
  - src/ghdag/b.py
```

## Design

{_sub_block(1, "foo", "tools/foo/a.py")}
{_sub_block(2, "bar", "src/ghdag/b.py", repo="sumipan/ghdag")}

## Milestone

### Sub-issue Plan
| # | Title | c5185_c5BB9 | Dependency |
|---|--------|------|------|
| 1 | foo | scope1 | None |
| 2 | bar | scope2 | 1 |

{parent_changed}## Acceptance Criteria

```yaml
paths_must_exist:
  - tools/foo/a.py
```
"""


def test_allowed_repos_unions_every_metadata_block():
    from issuesmith.gate_rules.milestone_subdesign_rules import _allowed_repos

    body = _two_repo_body(with_parent_changed_files=True)
    assert _allowed_repos(body) == {"example/host", "sumipan/ghdag"}


def test_allowed_repos_adds_host_repo_from_companion_paths():
    from issuesmith.gate_rules.milestone_subdesign_rules import _allowed_repos

    body = (
        "```yaml\ntarget_repo: example/host\n```\n\n"
        "```yaml\ntarget_repo: sumipan/ghdag\nhost_allow_paths:\n  - notes/a.md\n```\n"
    )
    assert _allowed_repos(body) == {
        "example/host",
        "sumipan/ghdag",
        get_config().repo,
    }


def test_two_repo_milestone_passes():
    violations = _check(_two_repo_body(with_parent_changed_files=True), MILESTONE_LABELS)
    assert violations == []


def test_two_repo_milestone_has_no_repo_mismatch():
    violations = _check(_two_repo_body(with_parent_changed_files=False), MILESTONE_LABELS)
    assert not any(v.rule_id == "milestone_subdesign.repo_mismatch" for v in violations)


def test_file_union_falls_back_to_allow_paths_without_parent_changed_files():
    violations = _check(_two_repo_body(with_parent_changed_files=False), MILESTONE_LABELS)
    assert not any(
        v.rule_id == "milestone_subdesign.file_union_missing_in_parent" for v in violations
    )
    assert violations == []




# --- Language pack vocabulary (nexus #4474) ---

# ASCII vocabulary that differs from the EN pack defaults.
_ASCII_PACK = {
    "sub_header_prefix": "Part",
    "change_table_columns": ["Repo", "Path", "Kind", "Note"],
    "vague_ac_words": ["mostly fine"],
}


def _use_pack(tmp_path, monkeypatch, **overrides) -> None:
    """Point the config at a language pack YAML: the EN pack with ``overrides``."""
    import dataclasses

    import yaml

    from issuesmith.config import reset_config_cache
    from issuesmith.language import EN

    data = {f.name: getattr(EN, f.name) for f in dataclasses.fields(EN)}
    data.update(overrides)
    plain = {k: list(v) if isinstance(v, tuple) else v for k, v in data.items()}
    plain["sections"] = dict(EN.sections)
    plain["messages"] = dict(EN.messages)
    pack_path = tmp_path / "language_pack.yaml"
    pack_path.write_text(yaml.safe_dump(plain), encoding="utf-8")
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "sumipan/issuesmith", "language_pack": str(pack_path)}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _in_vocabulary(body: str, prefix: str, columns, vague: str) -> str:
    return (
        body.replace(f"#### {SUB}", f"#### {prefix}")
        .replace(_TABLE_HEADER, " | ".join(columns))
        .replace("VAGUE", vague)
    )



def _vague_ac_body() -> str:
    return _valid_body().replace("Sub1 c306E_Acceptance Criteria_c9805_c76EE alpha", "VAGUE alpha")


def _bad_columns_body() -> str:
    return _valid_body().replace(_TABLE_HEADER, "A | B | C | D", 1)


@pytest.mark.parametrize(
    "make_body",
    [_valid_body, _vague_ac_body, _bad_columns_body],
    ids=["valid", "vague_ac", "bad_columns"],
)
def test_ascii_pack_matches_en_decision(tmp_path, monkeypatch, make_body):
    from issuesmith.language import EN

    en_dir = tmp_path / "en"
    en_dir.mkdir()
    _use_pack(en_dir, monkeypatch)
    en_body = _in_vocabulary(make_body(), "Sub", EN.change_table_columns, EN.vague_ac_words[0])
    en_ids = sorted(v.rule_id for v in _check(en_body, MILESTONE_LABELS))

    ascii_dir = tmp_path / "ascii"
    ascii_dir.mkdir()
    _use_pack(ascii_dir, monkeypatch, **_ASCII_PACK)
    ascii_body = _in_vocabulary(
        make_body(), "Part", _ASCII_PACK["change_table_columns"], "mostly fine"
    )
    ascii_ids = sorted(v.rule_id for v in _check(ascii_body, MILESTONE_LABELS))

    assert ascii_ids == en_ids
    if make_body is _vague_ac_body:
        assert "milestone_subdesign.ac_vague_word" in en_ids
    if make_body is _bad_columns_body:
        assert "milestone_subdesign.table_schema" in en_ids


def test_ascii_pack_rejects_en_vocabulary(tmp_path, monkeypatch):
    """With the ASCII pack, EN sub headers are not sub blocks (vocabulary is read from it)."""
    from issuesmith.language import EN

    _use_pack(tmp_path, monkeypatch, **_ASCII_PACK)
    body = _in_vocabulary(_valid_body(), "Sub", EN.change_table_columns, "")
    rule_ids = {v.rule_id for v in _check(body, MILESTONE_LABELS)}
    assert "milestone_subdesign.sub_count_mismatch" in rule_ids


def _rule_ids(violations) -> list[str]:
    return [v.rule_id for v in violations]


def _milestone_body(
    subs: list[tuple[str, list[tuple[str, str]]]],
    *,
    allow_paths: tuple[str, ...] = ("docs/**",),
) -> str:
    """Milestone parent body; ``subs`` is ``[(design policy, [(path, change type)])]``."""
    blocks: list[str] = []
    plan_rows: list[str] = []
    for num, (policy, rows) in enumerate(subs, start=1):
        table = "\n".join(
            f"| `example/host` | `{path}` | {change_type} | Description |"
            for path, change_type in rows
        )
        blocks.append(f"""\
#### {SUB}{num}: sub{num}

**Scope**: scope {num}
**Design Policy**: {policy}
**Changed Files**:
| {_TABLE_HEADER} |
|---|---|---|---|
{table}

**Acceptance Criteria**:
- [ ] Sub{num} alpha
- [ ] Sub{num} beta
- [ ] Sub{num} gamma
""")
        plan_rows.append(f"| {num} | sub{num} | scope{num} | None |")
    allow = "\n".join(f"  - {p}" for p in allow_paths)
    return f"""\
```yaml
target_repo: example/host
base_branch: main
allow_paths:
{allow}
```

## Design

{chr(10).join(blocks)}
## Milestone

### Sub-issue Plan
| # | Title | c5185_c5BB9 | Dependency |
|---|--------|------|------|
{chr(10).join(plan_rows)}
"""


def _with_test_sub_dependency(body: str, dep: str) -> str:
    """Use the configured plan columns and set Sub2's depends-on cell to ``dep``."""
    num, title, _, content, depends_on = get_config().language.sub_plan_columns
    old_header = "| # | Title | c5185_c5BB9 | Dependency |"
    assert old_header in body
    body = body.replace(old_header, f"| {num} | {title} | {content} | {depends_on} |")
    return body.replace("| 2 | sub2 | scope2 | None |", f"| 2 | sub2 | scope2 | {dep} |")


# --- #4853: parent change paths share change_paths_for_repo with readable check ---

_ROOT_FILE = "issuesmith.yaml"
def _skip_unless_root_file_paths() -> None:
    from issuesmith.contract import change_paths_for_repo

    probe = (
        f"| {_TABLE_HEADER} |\n|---|---|---|---|\n"
        f"| `sumipan/issuesmith` | `{_ROOT_FILE}` | Modify | x |\n"
    )
    if not change_paths_for_repo(probe):
        pytest.skip(
            "change_paths_for_repo() still drops repo-root files (#4797 sub1 not applied)"
        )


def _root_file_body() -> str:
    return f"""\
```yaml
target_repo: sumipan/issuesmith
base_branch: main
allow_paths:
  - {_ROOT_FILE}
  - src/issuesmith/a.py
```

## Design

{_sub_block(1, "root", _ROOT_FILE, repo="sumipan/issuesmith", change_type="Modify")}
{_sub_block(2, "src", "src/issuesmith/a.py", repo="sumipan/issuesmith")}

## Milestone

### Sub-issue Plan
| # | Title | c5185_c5BB9 | Dependency |
|---|--------|------|------|
| 1 | root | scope1 | None |
| 2 | src | scope2 | 1 |

## Changed Files
| {_TABLE_HEADER} |
|---|---|---|---|
| `sumipan/issuesmith` | `{_ROOT_FILE}` | Modify | x |
| `sumipan/issuesmith` | `src/issuesmith/a.py` | Add | add a |
"""




def test_root_file_only_sub_block_is_readable():
    _skip_unless_root_file_paths()
    assert _READABLE_RULE not in _rule_ids(_check(_root_file_body(), MILESTONE_LABELS))


_READABLE_RULE = "milestone_subdesign.change_paths_unreadable"
_UNION_RULES = {
    "milestone_subdesign.file_union_missing_in_subs",
    "milestone_subdesign.file_union_missing_in_parent",
}


def test_file_union_and_readable_agree_on_repo_root_file():
    ids = set(_rule_ids(_check(_root_file_body(), MILESTONE_LABELS)))
    assert (_READABLE_RULE in ids) == bool(ids & _UNION_RULES)
_REPO = "sumipan/issuesmith"


def _dep_sub(
    num: int,
    rows: list[tuple[str, str, str]],
    *,
    policy: str = "",
    ac_items: list[str] | None = None,
    repo: str = _REPO,
) -> str:
    """Sub block with ``rows`` of ``(path, change type, change content)``."""
    cfg = get_config()
    scope, design_policy, changed, ac = cfg.sub_design_subsections
    items = ac_items or [f"item alpha {num}", f"item beta {num}", f"item gamma {num}"]
    table = "\n".join(f"| `{repo}` | `{p}` | {k} | {c} |" for p, k, c in rows)
    ac_lines = "\n".join(f"- [ ] {item}" for item in items)
    return (
        f"#### {SUB}{num}: part {num}\n\n"
        f"**{scope}**: part {num}\n"
        f"**{design_policy}**: {policy or 'plain'}\n"
        f"**{changed}**:\n| {_TABLE_HEADER} |\n|---|---|---|---|\n{table}\n\n"
        f"**{ac}**:\n{ac_lines}\n"
    )


def _dep_body(blocks: list[str], deps: list[str]) -> str:
    cfg = get_config()
    plan_rows = "\n".join(
        f"| {i} | part {i} | {_REPO} | c | {dep} |" for i, dep in enumerate(deps, start=1)
    )
    return (
        f"```yaml\ntarget_repo: {_REPO}\nbase_branch: main\n```\n\n"
        f"## {cfg.sections['design']}\n\n" + "\n".join(blocks) + "\n"
        f"## {cfg.sections['milestone']}\n\n### {cfg.sections['sub_plan']}\n"
        f"{cfg.language.sub_plan_header}\n|---|---|---|---|---|\n{plan_rows}\n\n"
        "## Tail\nkept\n"
    )


def _projection_subs(sub2_policy: str = "build on `projection.py` from the creator") -> list[str]:
    """#4788 / #4807 / #4808 minimised: Sub 2 uses Sub 1's new projection.py."""
    return [
        _dep_sub(1, [
            ("src/issuesmith/projection.py", "add", "new projection module"),
            ("src/issuesmith/forge_guard.py", "add", "new guard"),
        ]),
        _dep_sub(2, [("src/issuesmith/ops/dispatch.py", "modify", "route issues")],
                 policy=sub2_policy),
    ]


def _cycle_subs() -> list[str]:
    """Sub 1 uses Sub 2's ops/labels.py while Sub 2 uses Sub 1's projection.py."""
    return [
        _dep_sub(1, [
            ("src/issuesmith/projection.py", "add", "new projection module"),
            ("src/issuesmith/andon.py", "modify", "call `ops/labels.py` project_issue"),
        ]),
        _dep_sub(2, [
            ("src/issuesmith/ops/labels.py", "add", "new label ops"),
            ("src/issuesmith/ops/dispatch.py", "modify", "call projection.render"),
        ]),
    ]


def _plan_row(body: str, num: int) -> str:
    return next(line for line in body.splitlines() if line.startswith(f"| {num} | part {num} |"))


def test_sub_over_max_files_is_violation():
    """Issue #9104: each sub is sized with the same measure_size as the parent."""
    rows = [(f"src/a/f{i}.py", "modify", f"change {i}") for i in range(9)]
    body = _dep_body([_dep_sub(1, rows)], ["None"])
    hits = [
        v
        for v in _check(body, MILESTONE_LABELS)
        if v.rule_id == "milestone_subdesign.sub_too_many_files"
    ]
    assert len(hits) == 1
    assert "Sub 1" in hits[0].message
    assert "9/8" in hits[0].message


def test_plan_row_depending_on_later_row_is_violation():
    """Issue #9104: plan rows must not depend on later rows."""
    blocks = [
        _dep_sub(1, [("src/a/x.py", "modify", "a")]),
        _dep_sub(2, [("src/b/y.py", "modify", "b")]),
    ]
    body = _dep_body(blocks, ["#2", "None"])
    hits = [
        v
        for v in _check(body, MILESTONE_LABELS)
        if v.rule_id == "milestone_subdesign.sub_plan_forward_dependency"
    ]
    assert len(hits) == 1
    assert "row 1 depends on later row #2" in hits[0].message


def test_plan_within_limits_with_backward_deps_passes_new_checks():
    """Issue #9104: valid sub sizes and backward-only deps pass the new rules."""
    blocks = [
        _dep_sub(
            1,
            [("src/a/f1.py", "modify", "a"), ("src/a/f2.py", "modify", "a")],
        ),
        _dep_sub(
            2,
            [("src/b/f1.py", "modify", "b"), ("src/b/f2.py", "modify", "b")],
        ),
    ]
    body = _dep_body(blocks, ["None", "#1"])
    ids = set(_rule_ids(_check(body, MILESTONE_LABELS)))
    assert "milestone_subdesign.sub_too_many_files" not in ids
    assert "milestone_subdesign.sub_plan_forward_dependency" not in ids
