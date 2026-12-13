"""Unit tests for ScopeSizeRules (B1 Issue size gate, nexus #3665)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config, reset_config_cache
from issuesmith.gate_rules.scope_size import ScopeSizeRules, measure_size

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
# Change-table header / change types, CJK encoded as cXXXX_ (tests/test_no_cjk.py).
_HEADER = (
    "| c30EA_c30DD_c30B8_c30C8_c30EA_ | c30D5_c30A1_c30A4_c30EB_c30D1_c30B9_ "
    "| c5909_c66F4_c7A2E_c5225_ | c5909_c66F4_c5185_c5BB9_ |\n|---|---|---|---|\n"
)
_MODIFY = "c4FEE_c6B63_"
_NEW = "c65B0_c898F_"
_DELETE = "c524A_c9664_"


def _decode(text: str) -> str:
    return re.sub(r"c([0-9A-F]{4})_?", lambda m: chr(int(m.group(1), 16)), text)


def _fixture(name: str) -> str:
    return _decode((_FIXTURES / name).read_text(encoding="utf-8"))


def _body(rows: list[tuple[str, str]], yaml_extra: str = "") -> str:
    table = "".join(f"| `sumipan/issuesmith` | `{p}` | {k} | x |\n" for p, k in rows)
    return _decode(
        "```yaml\ntarget_repo: sumipan/issuesmith\nbase_branch: main\n"
        f"{yaml_extra}"
        "```\n\n"
        "## Changed Files\n\n" + _HEADER + table
    )


def _vocabulary() -> dict:
    """scope_size vocabulary matching the fixtures' change types (host language)."""
    return {
        "delete_words": [_decode(_DELETE), "delete"],
        "new_words": [_decode(_NEW), "new", "add"],
    }


def _write_config(tmp_path: Path, monkeypatch, extra: dict | None = None) -> None:
    import dataclasses

    from issuesmith import config as config_module

    en = config_module.EN
    vocab = _vocabulary()
    pack_data = {f.name: getattr(en, f.name) for f in dataclasses.fields(en)}
    pack_data.update(vocab)
    pack_data["sections"] = dict(en.sections)
    pack_data["messages"] = dict(en.messages)
    pack_path = tmp_path / "language_pack.yaml"
    plain = {
        k: list(v) if isinstance(v, tuple) else v for k, v in pack_data.items()
    }
    pack_path.write_text(yaml.safe_dump(plain), encoding="utf-8")
    data: dict = {
        "repo": "sumipan/issuesmith",
        "language_pack": str(pack_path),
        "scope_size": {"max_concerns": 2},
    }
    for key, value in (extra or {}).items():
        if key == "scope_size":
            data["scope_size"].update(value)
        else:
            data[key] = value
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch)
    yield
    reset_config_cache()


def _ids(violations) -> set[str]:
    return {v.rule_id for v in violations}


# AC-1





def test_reduced_fixture_passes():
    assert ScopeSizeRules().check(_fixture("issue_3627_reduced.md"), []) == []


# AC-2


def test_milestone_label_skips_evaluation():
    body = _fixture("issue_3627_original.md")
    assert ScopeSizeRules().check(body, ["scope:milestone"]) == []


def test_configured_milestone_label_skips_only_matching_label(tmp_path, monkeypatch):
    """Refs #9819 — scope_size skip follows issuesmith.yaml milestone_label."""
    rows = [(f"src/a/f{i}.py", _MODIFY) for i in range(5)]
    rows += [(f"src/b/f{i}.py", _MODIFY) for i in range(4)]
    body = _body(rows)
    _write_config(tmp_path, monkeypatch, {"milestone_label": "other:parent"})
    assert ScopeSizeRules().check(body, ["other:parent"]) == []
    violations = ScopeSizeRules().check(body, ["scope:milestone"])
    assert _ids(violations) == {"scope_size.too_many_files"}


# AC-3


def test_boundary_eight_files_two_concerns_passes():
    rows = [(f"src/a/f{i}.py", _MODIFY) for i in range(4)]
    rows += [(f"src/b/f{i}.py", _MODIFY) for i in range(4)]
    assert ScopeSizeRules().check(_body(rows), []) == []


def test_nine_files_only_too_many_files():
    rows = [(f"src/a/f{i}.py", _MODIFY) for i in range(5)]
    rows += [(f"src/b/f{i}.py", _MODIFY) for i in range(4)]
    assert _ids(ScopeSizeRules().check(_body(rows), [])) == {"scope_size.too_many_files"}


def test_three_concerns_only_too_many_concerns():
    rows = [("src/a/x.py", _MODIFY), ("src/b/x.py", _MODIFY), ("src/c/x.py", _MODIFY)]
    assert _ids(ScopeSizeRules().check(_body(rows), [])) == {"scope_size.too_many_concerns"}


def test_duplicate_rows_are_counted_once():
    rows = [(f"src/a/f{i}.py", _MODIFY) for i in range(8)] + [("src/a/f0.py", _MODIFY)]
    assert ScopeSizeRules().check(_body(rows), []) == []


# AC-4



def test_delete_with_new_detected_outside_excludes():
    rows = [("src/a/old.py", _DELETE), ("src/a/new.py", _NEW)]
    assert _ids(ScopeSizeRules().check(_body(rows), [])) == {"scope_size.delete_with_new"}


def test_english_change_types_are_normalized():
    rows = [("src/a/x.py", "Delete"), ("src/a/y.py", "Add"), ("src/a/z.py", "update")]
    measure = measure_size(_body(rows))
    assert measure.kinds == frozenset({"delete", "new", "modify"})


def test_body_without_change_table_passes():
    body = "```yaml\ntarget_repo: sumipan/issuesmith\n```\n\n## Overview\nno table\n"
    assert ScopeSizeRules().check(body, []) == []










def test_grandparent_merge_at_root_is_named_root():
    rows = [(f"skill-{name}/SKILL.md", _MODIFY) for name in ("a", "b", "c")]
    rows += [(f"src/a/f{i}.py", _MODIFY) for i in range(2)]
    rows += [(f"src/b/f{i}.py", _MODIFY) for i in range(2)]
    measure = measure_size(_body(rows))
    # Concern keys (and their file sets) are unchanged; only the display differs.
    assert measure.concerns["."] == tuple(p for p, _ in rows[:3])
    violations = ScopeSizeRules().check(_body(rows), [])
    concern_violation = next(
        v for v in violations if v.rule_id == "scope_size.too_many_concerns"
    )
    assert "(src/a, src/b, root)" in concern_violation.message


def test_fix_hint_offers_atomic_and_staged_split():
    """Issue #9104: size violations steer toward atomic or staged manual splits."""
    rows = [("src/a/x.py", _MODIFY), ("src/b/x.py", _MODIFY), ("src/c/x.py", _MODIFY)]
    (violation,) = ScopeSizeRules().check(_body(rows), [])
    hint = violation.fix_hint
    cfg = get_config()
    assert "split: atomic" in hint
    assert "hard_max_files" in hint
    assert "stage" in hint.lower()
    assert cfg.scope_size.sub_plan_header not in hint
    assert not re.search(r"^\| 1 \|", hint, re.MULTILINE)


def test_three_concerns_pass_with_default_max_concerns(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, {"scope_size": {"max_concerns": 4}})
    rows = [("src/a/x.py", _MODIFY), ("src/b/x.py", _MODIFY), ("src/c/x.py", _MODIFY)]
    assert ScopeSizeRules().check(_body(rows), []) == []



def test_atomic_skips_delete_with_new():
    rows = [("src/a/old.py", _DELETE), ("src/a/new.py", _NEW)]
    body = _body(rows, yaml_extra="split: atomic\n")
    assert ScopeSizeRules().check(body, []) == []


def test_split_foo_still_triggers_scope_size():
    rows = [("src/a/x.py", _MODIFY), ("src/b/x.py", _MODIFY), ("src/c/x.py", _MODIFY)]
    body = _body(rows, yaml_extra="split: foo\n")
    assert _ids(ScopeSizeRules().check(body, [])) == {"scope_size.too_many_concerns"}


def test_body_without_yaml_still_triggers_scope_size():
    rows = [("src/a/x.py", _MODIFY), ("src/b/x.py", _MODIFY), ("src/c/x.py", _MODIFY)]
    table = "".join(f"| `sumipan/issuesmith` | `{p}` | {k} | x |\n" for p, k in rows)
    body = _decode("## Changed Files\n\n" + _HEADER + table)
    assert _ids(ScopeSizeRules().check(body, [])) == {"scope_size.too_many_concerns"}
