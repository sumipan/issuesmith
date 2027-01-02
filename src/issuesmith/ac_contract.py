"""ac_contract.py — extract and run the AC YAML contract (paths_must_exist etc.).

Interprets the ```yaml block in the Issue body's acceptance criteria section
(heading from the language pack) as a contract and checks paths_must_exist /
paths_must_not_exist / references_must_resolve / removed_trees /
greps_must_be_empty against the repository.

Callers:
- scripts/milestone-postcheck.py (CLI, with schema validation)
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from issuesmith.contract import acceptance_criteria_section
from issuesmith.errors import IssuesmithError
from issuesmith.gitcmd import nul_fields

_AC_CONTRACT_HINT = (
    "rewrite the first yaml block in the acceptance criteria section as a mapping"
)


class AcContractError(IssuesmithError, ValueError):
    """Acceptance criteria YAML contract exists but cannot be parsed as a mapping."""

    code = "INVALID_VALUE"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint or _AC_CONTRACT_HINT)


class GateMaterializationError(IssuesmithError, RuntimeError):
    """origin/base temporary worktree could not be materialized."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or f"fix the gate worktree or origin/base state: {message}",
        )


class GrepError(IssuesmithError, RuntimeError):
    """git grep failed while evaluating greps_must_be_empty."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint or f"fix the grep ref or pathspecs: {message}",
        )


_PATH_SUFFIXES = (".py", ".yaml", ".yml", ".json", ".toml", ".md", ".sh")

# post_merge kinds and the required keys per kind. Checked early by B1's
# b1_migration.post_merge_schema. The kinds and required keys are a schema that
# migration_plan checks early (post_merge_schema); manual_check is a human
# verification step.
KNOWN_POST_MERGE_KINDS: frozenset[str] = frozenset(
    {"stable_install", "tag", "restart", "manual_check"}
)
POST_MERGE_REQUIRED_FIELDS: dict[str, list[str]] = {
    "stable_install": ["repo", "path"],
    "tag": ["repo", "tag"],
    "restart": ["processes"],
    "manual_check": ["description"],
}
MANUAL_CHECK_DESCRIPTION_ERROR = "kind manual_check: description must be a non-empty string"


def manual_check_description(item: dict) -> str | None:
    """Return the description of a manual_check item, or None when it is missing/empty."""
    description = item.get("description")
    if not isinstance(description, str) or not description.strip():
        return None
    return description


def _git_log(repo_root: Path, path: str) -> str:
    try:
        r = subprocess.run(
            ["git", "log", "--oneline", "-3", "--", path],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode != 0:
            return ""
        return (r.stdout or "").strip()
    except OSError:
        return ""


_GLOB_CHARS = ("*", "?", "[")
_INVALID_PATH_DETAIL = "invalid path (must be a non-empty relative path without ..)"


def is_invalid_contract_path(value: object) -> bool:
    """Return True unless value is a non-empty str, relative, and without ``..`` segments."""
    if not isinstance(value, str) or not value.strip():
        return True
    pure = PurePosixPath(value)
    return pure.is_absolute() or ".." in pure.parts


def _is_glob(pattern: str) -> bool:
    return any(c in pattern for c in _GLOB_CHARS)


def _matching_paths(repo_root: Path, pattern: str) -> list[str]:
    """Return the repo_root-relative paths matching pattern, sorted.

    Patterns with glob characters (``* ? [``) are expanded with ``repo_root.glob``;
    plain paths yield ``[pattern]`` when they exist and ``[]`` otherwise.
    """
    if _is_glob(pattern):
        return sorted(str(m.relative_to(repo_root)) for m in repo_root.glob(pattern))
    return [pattern] if (repo_root / pattern).exists() else []


def _invalid_path_record(check: str, entry: object) -> dict:
    return {
        "check": check,
        "path": str(entry),
        "result": "FAIL",
        "detail": _INVALID_PATH_DETAIL,
        "git_log": "",
    }


def _not_a_path(value: str) -> bool:
    if is_invalid_contract_path(value):
        return True
    if any(ch.isspace() for ch in value):
        return True
    if "->" in value or "→" in value or "=>" in value:
        return True
    return False


_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _looks_like_file_path(value: str) -> bool:
    if _URL_SCHEME_RE.match(value):
        return False
    if "/" in value or value.startswith("."):
        return True
    return value.endswith(_PATH_SUFFIXES)


def _resolve_reference_path(repo_root: Path, value: str, source_file: str) -> bool:
    candidate_roots = [repo_root, repo_root / "scripts"]
    if "schedule.yaml" in source_file and not value.startswith("/"):
        candidate_roots.insert(0, repo_root / "scripts")
    for root in candidate_roots:
        if _is_glob(value):
            if _matching_paths(root, value):
                return True
        elif (root / value).exists():
            return True
    return False


def normalize_grep_entry(entry: object) -> tuple[dict | None, str | None]:
    """Normalize one greps_must_be_empty entry.

    Returns ``(normalized_dict, None)`` when valid, else ``(None, reason)``.
    """
    if not isinstance(entry, dict):
        return None, "grep entry must be a mapping"
    pattern = entry.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return None, "pattern must be a non-empty string"
    try:
        re.compile(pattern)
    except re.error as exc:
        return None, f"pattern is not a valid regex: {exc}"
    paths = entry.get("paths")
    if not isinstance(paths, list) or not paths:
        return None, "paths must be a non-empty list"
    for path in paths:
        if is_invalid_contract_path(path):
            return None, f"invalid path in paths: {path!r}"
    exclude_raw = entry.get("exclude", [])
    if exclude_raw is None:
        exclude_raw = []
    if not isinstance(exclude_raw, list):
        return None, "exclude must be a list when present"
    exclude: list[str] = []
    for path in exclude_raw:
        if is_invalid_contract_path(path):
            return None, f"invalid path in exclude: {path!r}"
        exclude.append(path)
    extra = set(entry.keys()) - {"pattern", "paths", "exclude"}
    if extra:
        return None, f"unexpected keys in grep entry: {sorted(extra)}"
    return {"pattern": pattern, "paths": list(paths), "exclude": exclude}, None


def grep_matches(repo_root: Path, entry: dict, *, ref: str | None = None) -> list[str]:
    """Return sorted repo-relative paths matching ``entry`` via ``git grep``.

    ``ref=None`` searches the working tree (including untracked files). When
    ``ref`` is set, uses ``git grep <ref>`` and strips the ``<ref>:`` prefix.
    Exit code 1 (no matches) yields ``[]``; other non-zero exits raise :class:`GrepError`.
    """
    pattern = entry["pattern"]
    pathspecs = list(entry["paths"])
    for ex in entry.get("exclude", []):
        pathspecs.append(f":(exclude){ex}")
    if ref is None:
        cmd = [
            "git",
            "grep",
            "--untracked",
            "-l",
            "-z",
            "-E",
            "-e",
            pattern,
            "--",
            *pathspecs,
        ]
    else:
        cmd = ["git", "grep", "-l", "-z", "-E", "-e", pattern, ref, "--", *pathspecs]
    result = subprocess.run(
        cmd, cwd=repo_root, capture_output=True, text=True, check=False
    )
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise GrepError(
            detail or f"git grep failed (exit {result.returncode})",
            hint="run the git grep command in the repo root and fix ref or pathspecs",
        )
    lines = nul_fields(result.stdout or "")
    if ref:
        prefix = f"{ref}:"
        lines = [
            line[len(prefix) :] if line.startswith(prefix) else line for line in lines
        ]
    return sorted(lines)


def normalize_reference_entry(ref: Any) -> tuple[str | None, str | None, str | None]:
    """Normalize one references_must_resolve entry.

    Returns (file, key_path, error_kind).
    error_kind is None (valid), 'symbol_form' (path::symbol), 'not_a_path', or 'invalid'.
    """
    if isinstance(ref, str):
        if not ref:
            return None, None, "invalid"
        if "::" in ref:
            return None, None, "symbol_form"
        if _not_a_path(ref):
            return None, None, "not_a_path"
        return ref, None, None
    if isinstance(ref, dict):
        extra = set(ref.keys()) - {"file", "key_path"}
        if extra:
            return None, None, "invalid"
        file_val = ref.get("file")
        key_path = ref.get("key_path")
        if not isinstance(file_val, str) or not file_val:
            return None, None, "invalid"
        if key_path is not None and (not isinstance(key_path, str) or not key_path):
            return None, None, "invalid"
        if "::" in file_val:
            return None, None, "symbol_form"
        if _not_a_path(file_val):
            return None, None, "not_a_path"
        return file_val, key_path, None
    return None, None, "invalid"


def extract_key_path_values(data: Any, key_path: str) -> list[Any]:
    """Collect values along key_path, expanding ``*`` one level only."""
    parts = key_path.split(".")
    current: list[Any] = [data]

    for part in parts:
        next_values: list[Any] = []
        for item in current:
            if part == "*":
                if isinstance(item, dict):
                    next_values.extend(item.values())
                elif isinstance(item, list):
                    next_values.extend(item)
            elif isinstance(item, dict) and part in item:
                next_values.append(item[part])
        current = next_values

    flattened: list[Any] = []
    for value in current:
        if isinstance(value, list):
            flattened.extend(value)
        else:
            flattened.append(value)
    return flattened


def _ac_contract_error_for_yaml(exc: yaml.YAMLError) -> AcContractError:
    problem = getattr(exc, "problem_mark", None)
    if problem is not None:
        line = problem.line + 1
        column = problem.column + 1
        message = f"failed to parse acceptance criteria yaml at line {line} column {column}"
    else:
        message = "failed to parse acceptance criteria yaml"
    return AcContractError(message)


def extract_contract_from_body(body: str) -> dict | None:
    """Extract and parse the first ```yaml block in the acceptance criteria section.

    The heading is ``get_config().sections["acceptance_criteria"]`` (from the language
    pack); numbered or decorated variants (e.g. ``## 7. Acceptance Criteria (AC)``)
    also match. Returns ``None`` when the section or yaml fence is missing. Raises
    :class:`AcContractError` when the fence is present but the content is not a
    parseable mapping.
    """
    section = acceptance_criteria_section(body)
    if section is None:
        return None
    yaml_match = re.search(r"^```yaml\n(.*?)\n```", section, re.DOTALL | re.MULTILINE)
    if not yaml_match:
        return None
    try:
        data = yaml.safe_load(yaml_match.group(1))
    except yaml.YAMLError as exc:
        raise _ac_contract_error_for_yaml(exc) from exc
    if not isinstance(data, dict):
        kind = type(data).__name__
        raise AcContractError(
            f"acceptance criteria yaml must be a mapping, got {kind}"
        )
    return data


def run_checks(contract: dict, repo_root: Path, *, base_ref: str = "HEAD") -> list[dict]:
    records: list[dict] = []

    post_merge = contract.get("post_merge")
    if post_merge is not None:
        if not isinstance(post_merge, list):
            records.append(
                {
                    "check": "post_merge_schema",
                    "path": "post_merge",
                    "result": "FAIL",
                    "detail": "post_merge must be a list",
                    "git_log": "",
                }
            )
        else:
            for i, item in enumerate(post_merge):
                if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
                    detail = "each post_merge item must be a dict with kind: str"
                elif item["kind"] not in KNOWN_POST_MERGE_KINDS:
                    detail = (
                        f"unknown kind: {item['kind']}; allowed: "
                        + ", ".join(POST_MERGE_REQUIRED_FIELDS)
                    )
                elif item["kind"] == "manual_check":
                    description = manual_check_description(item)
                    if description is None:
                        detail = MANUAL_CHECK_DESCRIPTION_ERROR
                    else:
                        # Not a failure: listed as a pending manual verification
                        records.append(
                            {
                                "check": "post_merge_manual_check",
                                "path": f"post_merge[{i}]",
                                "result": "MANUAL",
                                "detail": description,
                                "git_log": "",
                            }
                        )
                        continue
                else:
                    continue
                records.append(
                    {
                        "check": "post_merge_schema",
                        "path": f"post_merge[{i}]",
                        "result": "FAIL",
                        "detail": detail,
                        "git_log": "",
                    }
                )

    for path in contract.get("paths_must_exist", []):
        if is_invalid_contract_path(path):
            records.append(_invalid_path_record("paths_must_exist", path))
            continue
        matches = _matching_paths(repo_root, path)
        is_glob = _is_glob(path)
        if matches:
            records.append(
                {
                    "check": "paths_must_exist",
                    "path": path,
                    "result": "PASS",
                    "detail": (
                        f"glob matched {len(matches)}: {', '.join(matches[:3])}"
                        if is_glob
                        else ""
                    ),
                    "git_log": "",
                }
            )
        else:
            records.append(
                {
                    "check": "paths_must_exist",
                    "path": path,
                    "result": "FAIL",
                    "detail": "glob matched nothing" if is_glob else "file not found",
                    "git_log": _git_log(repo_root, path),
                }
            )

    for pattern in contract.get("paths_must_not_exist", []):
        if is_invalid_contract_path(pattern):
            records.append(_invalid_path_record("paths_must_not_exist", pattern))
            continue
        rel_paths = _matching_paths(repo_root, pattern)
        if not rel_paths:
            records.append(
                {
                    "check": "paths_must_not_exist",
                    "path": pattern,
                    "result": "PASS",
                    "detail": "",
                    "git_log": "",
                }
            )
        else:
            for rel in rel_paths:
                records.append(
                    {
                        "check": "paths_must_not_exist",
                        "path": rel,
                        "result": "FAIL",
                        "detail": f"glob matched: {pattern}; matched: {', '.join(rel_paths)}",
                        "git_log": _git_log(repo_root, rel),
                    }
                )

    for ref in contract.get("references_must_resolve", []):
        source, key_path, error_kind = normalize_reference_entry(ref)
        if error_kind == "symbol_form":
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": str(ref),
                    "result": "FAIL",
                    "detail": (
                        "unsupported reference form (path::symbol);"
                        " use a file path or {file, key_path}"
                    ),
                    "git_log": "",
                }
            )
            continue
        if error_kind == "not_a_path":
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": str(ref),
                    "result": "FAIL",
                    "detail": (
                        "not a file path (write a single relative file path, or "
                        f"{{file, key_path}}): {ref}"
                    ),
                    "git_log": "",
                }
            )
            continue
        if error_kind is not None:
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": str(ref),
                    "result": "FAIL",
                    "detail": f"invalid reference entry (expected str or {{file, key_path}}): {ref!r}",
                    "git_log": "",
                }
            )
            continue
        if source is None:
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": str(ref),
                    "result": "FAIL",
                    "detail": f"invalid reference entry (expected str or {{file, key_path}}): {ref!r}",
                    "git_log": "",
                }
            )
            continue
        source_path = repo_root / source
        if not source_path.exists():
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": source,
                    "result": "FAIL",
                    "detail": f"source file not found: {source}",
                    "git_log": _git_log(repo_root, source),
                }
            )
            continue

        if not key_path:
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": source,
                    "result": "PASS",
                    "detail": "",
                    "git_log": "",
                }
            )
            continue

        try:
            data = yaml.safe_load(source_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            records.append(
                {
                    "check": "references_must_resolve",
                    "path": source,
                    "result": "FAIL",
                    "detail": f"cannot read {source} as YAML: {exc}",
                    "git_log": "",
                }
            )
            continue
        values = extract_key_path_values(data, key_path)
        path_values = [v for v in values if isinstance(v, str) and _looks_like_file_path(v)]

        if not path_values:
            continue

        for value in path_values:
            if _resolve_reference_path(repo_root, value, source):
                records.append(
                    {
                        "check": "references_must_resolve",
                        "path": f"{source}#{key_path}={value}",
                        "result": "PASS",
                        "detail": "",
                        "git_log": "",
                    }
                )
            else:
                records.append(
                    {
                        "check": "references_must_resolve",
                        "path": f"{source}#{key_path}={value}",
                        "result": "FAIL",
                        "detail": f"reference not found: {value}",
                        "git_log": _git_log(repo_root, value),
                    }
                )

    for tree in contract.get("removed_trees", []):
        result = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "--name-only", base_ref, tree],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            records.append(
                {
                    "check": "removed_trees",
                    "path": tree,
                    "result": "FAIL",
                    "detail": f"git ls-tree failed for {base_ref}: {stderr}",
                    "git_log": "",
                }
            )
            continue
        tracked = nul_fields(result.stdout or "")
        records.append(
            {
                "check": "removed_trees",
                "path": tree,
                "result": "PASS" if not tracked else "FAIL",
                "detail": (
                    ""
                    if not tracked
                    else f"{len(tracked)} files remain (e.g. {tracked[0]})"
                ),
                "git_log": "",
            }
        )

    for raw_entry in contract.get("greps_must_be_empty", []):
        normalized, err = normalize_grep_entry(raw_entry)
        if err is not None:
            pattern_label = (
                raw_entry.get("pattern")
                if isinstance(raw_entry, dict)
                else str(raw_entry)
            )
            records.append(
                {
                    "check": "greps_must_be_empty",
                    "path": str(pattern_label),
                    "result": "FAIL",
                    "detail": err,
                    "git_log": "",
                }
            )
            continue
        assert normalized is not None
        pattern = normalized["pattern"]
        try:
            hits = grep_matches(repo_root, normalized)
        except GrepError as exc:
            records.append(
                {
                    "check": "greps_must_be_empty",
                    "path": pattern,
                    "result": "FAIL",
                    "detail": str(exc),
                    "git_log": "",
                }
            )
            continue
        records.append(
            {
                "check": "greps_must_be_empty",
                "path": pattern,
                "result": "FAIL" if hits else "PASS",
                "detail": ", ".join(hits) if hits else "",
                "git_log": "",
            }
        )

    return records
