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
    severity: str
    message: str
    location: str | None
    auto_fixable: bool
    fix_hint: str | None
```

| Field | Type | Description |
|------------|----|------|
| `rule_id` | `str` | Rule identifier (e.g. `cp1.forbidden_word.todo`) |
| `severity` | `str` | Severity. `"fail"` is a blocking violation, `"warn"` is a warning |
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

See `cp1.py` (CP1 gate) and `m2.py` (M2 gate) for existing examples.

## Utilities (`issuesmith.gate_rules.common`)

```python
from issuesmith.gate_rules.common import strip_code_regions

stripped = strip_code_regions(body)
```

`strip_code_regions(body: str) -> str` returns the Issue body with fenced code blocks (ranges enclosed in ` ``` `) and inline code spans (`` `...` ``) removed. Call it inside `check()` before pattern matching so forbidden words inside code are not false positives.

## Existing rules

### cp1 — forbidden words and intentional hold

Returns a `severity="fail"` violation when the Issue body (code excluded) contains one of the following patterns. Non-ASCII patterns are identified by rule ID; see `cp1.py` for their definitions.

| rule_id | Pattern | Notes |
|---------|------------|------|
| `cp1.forbidden_word.todo` | `TODO:` | |
| `cp1.forbidden_word.tbd` | `TBD` | |
| `cp1.forbidden_word.youkakunin` | Non-ASCII forbidden word | Means "needs confirmation" |
| `cp1.forbidden_word.mitei` | Non-ASCII forbidden word | Means "undecided"; the longer word meaning "undefined" is excluded |
| `cp1.forbidden_word.kentouchuu` | Non-ASCII forbidden word | Means "under consideration" |
| `cp1.forbidden_word.user_confirm` | Non-ASCII forbidden phrase | Means "ask the user" |
| `cp1.intentional_hold` | `cp1_must_fail: true` in the YAML frontmatter | Intentional hold; must be released manually (`auto_fixable: false`) |

Every forbidden-word violation is `auto_fixable: true` (fixed automatically in the B1 phase).

### m2 — acceptance criteria section check

| rule_id | Condition | severity |
|---------|------|---------|
| `m2.ac_section_missing` | The acceptance criteria section (`## <sections.acceptance_criteria>`) does not exist | `warn` |
| `m2.unchecked_ac` | The section has one or more unchecked checkboxes (`- [ ]`) | `fail` |

Returns an empty list when the section exists and has zero unchecked checkboxes.

### allow_paths_forbidden — allow_paths vs forbidden_pr_paths overlap

Runs before LLM when the host registers this gate on P0. Compares Issue YAML
`allow_paths` and `host_allow_paths` against host config `forbidden_pr_paths`
(same normalization and fixture / `forbidden_pr_paths_except` skips as P3
`pr_scope`). Skipped when `scope_gate:` is present in the Issue YAML.

| rule_id | Condition | severity |
|---------|-----------|----------|
| `allow_paths_forbidden.overlap` | A normalized allow path overlaps a forbidden pattern (`fnmatch` either way) | `fail` |

## gate-preflight CLI

`python -m issuesmith gate-preflight` imports `issuesmith.gate_rules` to register rules. Pass either `--gate <name>` (rule-class `issuesmith.gate_registry.GATE_REGISTRY`) or `--step <step id>` (`issuesmith.yaml` `steps.<id>.requires`). `--gate` and `--step` are mutually exclusive; one is required.

```bash
# Run the CP1 gate against body.md
python -m issuesmith gate-preflight --gate cp1 --body-file body.md

# Also consider labels (labels.txt holds one label per line)
python -m issuesmith gate-preflight --gate cp1 --body-file body.md --labels-file labels.txt

# Run the M2 gate
python -m issuesmith gate-preflight --gate m2 --body-file body.md

# Run issue-kind gates declared on step p1 (skips worktree/artifact gates and deps)
python -m issuesmith gate-preflight --step p1 --body-file body.md --labels-file labels.txt
```

### `--gate` output

The output is a JSON array: `[]` when there are no violations, otherwise a list of `Violation` objects. Exit code is **1** when any violation has `severity: "fail"`, otherwise **0** (`warn` violations are included and do not affect the exit code). If `--body-file` or `--labels-file` points to a path that does not exist, stderr is `error[NOT_FOUND]:` with exit code **1** and stdout is empty.

```json
[
  {
    "rule_id": "cp1.forbidden_word.todo",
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
