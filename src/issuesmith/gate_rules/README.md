# gate_rules

issuesmith's gate check mechanism. Each gate implements the `GateRule` protocol and registers itself in `GATE_REGISTRY`; the registered gates then validate an Issue body and its labels.

## GateRule protocol

```python
class GateRule(Protocol):
    def check(self, body: str, labels: list[str]) -> list[Violation]: ...
```

| Argument | Type | Description |
|------|----|------|
| `body` | `str` | Full Issue body (Markdown text) |
| `labels` | `list[str]` | Names of the labels on the Issue |
| Return value | `list[Violation]` | Violations found (an empty list when there are none) |

## Violation

```python
@dataclass
class Violation:
    rule_id: str
    severity: str  # "fail" or "warn"
    message: str
    location: str | None
    auto_fixable: bool
    fix_hint: str | None
```

| Field | Type | Description |
|------------|----|------|
| `rule_id` | `str` | Rule identifier (e.g. `design_lint.forbidden_word.todo`) |
| `severity` | `str` | Severity. Only `"fail"` (blocking) and `"warn"` (warning) are accepted; any other value raises `InvalidValueError` on construction |
| `message` | `str` | Human-readable error message |
| `location` | `str \| None` | Text of the violating location (optional) |
| `auto_fixable` | `bool` | Whether the B1 phase can fix it automatically |
| `fix_hint` | `str \| None` | Hint for the fix (optional) |

Hosts decide on `rule_id`; `message` and `fix_hint` are English literals. Text a gate posts to GitHub (e.g. the `scope_breadth` auto-narrowing note) comes from the language pack (`get_config().language.messages`), and the Issue body headings a gate reads come from `get_config().sections`.

## GATE_REGISTRY

```python
GATE_REGISTRY: dict[str, type[GateRule]] = {}
```

Keys are gate names (`"design_lint"`, `"ac_complete"`, ...); values are classes implementing `GateRule` (the class itself, not an instance).

The end of `gate_rules/__init__.py` imports every gate module; registration in `GATE_REGISTRY` happens as an import side effect.

## Adding a new rule

1. Create `gate_rules/<gate_name>.py`
2. Define a class that satisfies the `GateRule` protocol and implement `check()`

   ```python
   from issuesmith.gate_rules import GATE_REGISTRY, GateRule, Violation

   class MyGateRules:
       def check(self, body: str, labels: list[str]) -> list[Violation]:
           violations: list[Violation] = []
           # implement the check logic
           return violations
   ```

3. Register it in `GATE_REGISTRY` at the end of the file

   ```python
   GATE_REGISTRY["<gate_name>"] = MyGateRules
   ```

4. Add an import at the end of `gate_rules/__init__.py`

   ```python
   import issuesmith.gate_rules.<gate_name>  # noqa: E402, F401
   ```

See `ac_complete_rules.py` (`ac_complete` gate) and `design_lint_rules.py` (`design_lint` gate) for existing examples.

## Utilities (`issuesmith.gate_rules.common`)

```python
from issuesmith.gate_rules.common import strip_code_regions

stripped = strip_code_regions(body)
```

`strip_code_regions(body: str) -> str` returns the Issue body with fenced code blocks (ranges enclosed in ` ``` `) and inline code spans (`` `...` ``) removed. Call it inside `check()` before pattern matching so forbidden words inside code are not false positives.

## Existing rules

### design_lint — forbidden words and intentional hold

Returns a `severity="fail"` violation when the Issue body (code excluded) matches one of the following patterns (from `DesignLintRules.FAIL_PATTERNS`).

| rule_id | Pattern | Notes |
|---------|------------|------|
| `design_lint.forbidden_word.todo` | `TODO:` | `auto_fixable: true` |
| `design_lint.forbidden_word.tbd` | `TBD` | `auto_fixable: true` |
| `design_lint.forbidden_word.youkakunin` | `(?i)\b(?:needs confirmation\|to be confirmed)\b` | `auto_fixable: true` |
| `design_lint.forbidden_word.mitei` | `(?i)\bundecided\b` | `auto_fixable: true` |
| `design_lint.forbidden_word.kentouchuu` | `(?i)\bunder consideration\b` | `auto_fixable: true` |
| `design_lint.forbidden_word.user_confirm` | `(?i)\b(?:confirm\|check) with the user\b` | `auto_fixable: true` |
| `design_lint.intentional_hold` | `cp1_must_fail: true` in the leading YAML block | Intentional hold; must be released manually (`auto_fixable: false`) |

`design_lint` also checks the YAML contract and milestone sub-design rules (see `design_lint_rules.py`).

### ac_complete — acceptance criteria section check

| rule_id | Condition | severity |
|---------|------|---------|
| `ac_complete.ac_section_missing` | The acceptance criteria section (`## <sections.acceptance_criteria>`) does not exist | `warn` |
| `ac_complete.unchecked_ac` | The section has one or more unchecked checkboxes (`- [ ]` or `* [ ]`, including items below `###` subheadings) | `fail` |

Returns an empty list when the section exists and has zero unchecked checkboxes.

### allow_paths_forbidden — allow_paths vs forbidden_pr_paths overlap

Runs before LLM when the host registers this gate on P0. Compares Issue YAML
`allow_paths` and `host_allow_paths` against host config `forbidden_pr_paths`
(same normalization and fixture / `forbidden_pr_paths_except` skips as P3
`pr_scope`). Skipped when `scope_gate:` is present in the Issue YAML.

| rule_id | Condition | severity |
|---------|-----------|----------|
| `allow_paths_forbidden.overlap` | A normalized allow path overlaps a forbidden pattern (`fnmatch` either way) | `fail` |
| `allow_paths_forbidden.metadata_unreadable` | The leading yaml metadata block cannot be parsed, so nothing was checked | `warn` |

## gate-preflight CLI

`python -m issuesmith gate-preflight` imports `issuesmith.gate_rules` to register rules. Pass either `--gate <name>` (rule-class `issuesmith.gate_registry.GATE_REGISTRY`) or `--step <step id>` (`issuesmith.yaml` `steps.<id>.requires`). `--gate` and `--step` are mutually exclusive; one is required.

```bash
# Run the design_lint gate against body.md
python -m issuesmith gate-preflight --gate design_lint --body-file body.md

# Also consider labels (labels.txt holds one label per line)
python -m issuesmith gate-preflight --gate design_lint --body-file body.md --labels-file labels.txt

# Run the ac_complete gate
python -m issuesmith gate-preflight --gate ac_complete --body-file body.md

# Run issue-kind gates declared on step p1 (skips worktree/artifact gates and deps)
python -m issuesmith gate-preflight --step p1 --body-file body.md --labels-file labels.txt
```

### `--gate` output

The output is a JSON array: `[]` when there are no violations, otherwise a list of `Violation` objects. Exit code is **1** when any violation has `severity: "fail"`, otherwise **0** (`warn` violations are included and do not affect the exit code). If `--body-file` or `--labels-file` points to a path that does not exist, stderr is `error[NOT_FOUND]:` with exit code **1** and stdout is empty.

```json
[
  {
    "rule_id": "design_lint.forbidden_word.todo",
    "severity": "fail",
    "message": "TODO: remains",
    "location": null,
    "auto_fixable": true,
    "fix_hint": "replace it with a concrete description"
  }
]
```

### `--step` output

Stdout is one JSON object: `step`, `violations`, and `skipped`. Each violation is a `Violation` object plus a `gate` field (the `requires` id that produced it). Gates with `input_kind` other than `issue` and the `deps` gate are listed in `skipped` and are not executed. Exit code is **1** when any violation has `severity: "fail"`, otherwise **0** (`warn` violations are included and do not affect the exit code).

```json
{
  "step": "p1",
  "violations": [
    {
      "rule_id": "lint.e501",
      "severity": "fail",
      "message": "line too long",
      "location": null,
      "auto_fixable": true,
      "fix_hint": "wrap the line",
      "gate": "lint"
    }
  ],
  "skipped": ["base_freshness", "deps", "tests"]
}
```

## verify --body-file

Use `python -m issuesmith verify <step> --body-file <path>` to run the same design-doc checks as post-step `verify` on a draft body without a forge Issue number. This calls `collect_violations` (the shared B1 gate bundle plus host `requires` issue gates), not `gate-preflight --step`, which only runs `steps.<id>.requires` issue-kind gates.

```bash
python -m issuesmith verify b1 --body-file body.md
python -m issuesmith verify b1 --body-file body.md --labels-file labels.txt --json
python -m issuesmith verify b1 42 --body-file body.md --json
```

With `--json`, stdout is one object: `step`, `issue` (int or null), `violations` (each element is a `Violation` via `dataclasses.asdict`), and `limits`. The `limits.scope_size` fields come from `issuesmith.yaml` `scope_size`. The `limits.scope_gate` fields follow the same metadata override path as the `scope_breadth` gate (`scope_gate` in the Issue YAML front matter overrides config defaults). Deterministic recovery is not applied on this path; `auto_fixable` on each violation indicates what full `verify` could fix on GitHub. Exit code is **1** when any violation has `severity: fail`, otherwise **0**. Missing `--body-file` or `--labels-file` paths yield `error[NOT_FOUND]:` with exit code **1** and empty stdout.
