"""CP1/B1 scope coupling gate (#3520).

Verifies that files referencing deleted paths stay within allow_paths (or
``paths_must_not_exist``), and that ``paths_must_not_exist`` entries are
justified against the change table and base-branch checkout.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import subprocess
from pathlib import Path

from issuesmith.ac_contract import AcContractError, extract_contract_from_body
from issuesmith.body_editor import get_section
from issuesmith.config import get_config
from issuesmith.context_hook import parse_issue_metadata
from issuesmith.contract import change_paths_for_repo, extract_change_table_rows
from issuesmith.errors import IssuesmithError
from issuesmith.gate_registry import GATE_REGISTRY, Violation
from issuesmith.gate_rules.common import parse_allow_paths
from issuesmith.gitcmd import grep_z_lines, nul_fields
from issuesmith.scope_gate import resolve_scope_root

logger = logging.getLogger(__name__)

class ScopeCheckUnavailable(IssuesmithError, RuntimeError):
    """A scope check had something to verify but git could not answer."""

    code = "FAILED"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f"scope check unavailable: {reason}",
            hint="make sure the target clone is a readable git repository with a commit",
        )


# Python builtins and common verbs that generate too many false-positive grep hits.
_DEFAULT_IGNORE_SYMBOLS: frozenset[str] = frozenset("""
    get set add new run try use has can put pop
    map key log dir str int any all not and or
    for if do is in to on of as at by up
    def cls self args kwargs true false none type
    list dict bool init next iter len max min
    open read write send main test call end raw
    base path file data line item name node root
    copy deep lock wait stop exit skip done load
    save find make build check parse create update
    delete apply error value result output input
    count index start close reset fetch order state
    issue label body repo step gate rule hook task
    queue config engine model forge token cache event
    level stage phase scope limit batch block match
    entry field table class raise yield await async
    import return assert except lambda global local
    append extend remove insert format encode decode
    split strip lower upper replace search compile
    object module package version release commit branch
    merge rebase status report record metric trace
    verify validate extract convert register dispatch
    collect process execute resolve compute measure
    readme changelog license makefile pyproject setup
    skill agents claude cursor codex
""".split())

# Common file names (extension included) that are never useful as grep keys (#4076).
_IGNORE_FILENAMES: frozenset[str] = frozenset({
    "README.md", "CHANGELOG.md", "LICENSE", "Makefile",
    "pyproject.toml", "__init__.py", "SKILL.md",
})

# Move / rename verbs are not part of the language pack; the pack's delete words are added
# at call time (see _delete_move_keywords).
_MOVE_KEYWORDS: tuple[str, ...] = ("move", "rename")


def _delete_move_keywords() -> tuple[str, ...]:
    """Change-type words of delete / move / rename rows, lower-cased."""
    delete_words = tuple(w.lower() for w in get_config().language.delete_words)
    return delete_words + _MOVE_KEYWORDS


def _contract_or_empty(body: str) -> dict:
    """Return the AC contract mapping, or ``{}`` when missing or broken."""
    try:
        return extract_contract_from_body(body) or {}
    except AcContractError:
        return {}


def _is_valid_key(key: str) -> bool:
    if len(key) <= 3:
        return False
    if key in _IGNORE_FILENAMES:
        return False
    kl = key.lower()
    if kl in _DEFAULT_IGNORE_SYMBOLS:
        return False
    return True


def _in_allow_paths(file_path: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if file_path == pat:
            return True
        if fnmatch.fnmatch(file_path, pat):
            return True
    return False


def _yaml_list(paths: list[str]) -> str:
    return "\n".join(f"  - {p}" for p in paths)


# ---------------------------------------------------------------------------
# paths_must_not_exist contract validity (#4257)
# ---------------------------------------------------------------------------

PATHS_MUST_NOT_EXIST_RULE_ID = "scope_coupling.paths_must_not_exist_unjustified"


def _current_sub_re() -> re.Pattern[str]:
    """``<sub_header_prefix>N <derived_from_phrase>`` in a child body (group 1 = N)."""
    language = get_config().language
    return re.compile(
        re.escape(language.sub_header_prefix)
        + r"(\d+)\s+"
        + re.escape(language.derived_from_phrase)
    )


def _parent_number_re() -> re.Pattern[str]:
    """``<parent_issue_label>: #N`` line of a child body (group 1 = N)."""
    return re.compile(
        "^" + re.escape(get_config().language.parent_issue_label) + r":\s*#(\d+)",
        re.MULTILINE,
    )


def _tracked_path_exists(repo_path: Path, base_branch: str, path: str) -> bool:
    """Return True when ``path`` is tracked at ``base_branch`` in ``repo_path``.

    Raises :class:`ScopeCheckUnavailable` when no ref can be resolved.
    """
    resolved_any = False
    for ref in (f"origin/{base_branch}", base_branch, "HEAD"):
        try:
            verify = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet",
                 f"{ref}^{{commit}}"],
                capture_output=True,
                check=False,
            )
            if verify.returncode != 0:
                continue
            resolved_any = True
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "cat-file", "-e", f"{ref}:{path}"],
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise ScopeCheckUnavailable(f"git could not run in {repo_path}: {exc}") from exc
        if proc.returncode == 0:
            return True
    if not resolved_any:
        raise ScopeCheckUnavailable(
            f"no commit found for origin/{base_branch}, {base_branch} or HEAD in {repo_path}"
        )
    return False


def _deleted_paths_in_body(body: str, target_repo: str) -> set[str]:
    """Paths declared as deletion rows in the Issue body's change table(s)."""
    delete_words = [w.lower() for w in get_config().scope_size.delete_words]
    deleted: set[str] = set()
    for repo, path, change_type in extract_change_table_rows(body):
        if repo and target_repo and repo != target_repo:
            continue
        ct_lower = change_type.lower()
        if any(w in ct_lower for w in delete_words):
            deleted.add(path)
    return deleted


def _current_sub_number(body: str) -> int | None:
    match = _current_sub_re().search(body)
    return int(match.group(1)) if match else None


def _body_with_sub_blocks(body: str) -> str | None:
    """Return a body that contains milestone sub blocks (self or fetched parent)."""
    from issuesmith.gate_rules.milestone_subdesign_rules import extract_sub_blocks

    if extract_sub_blocks(body):
        return body
    parent_match = _parent_number_re().search(body)
    if not parent_match:
        return None
    parent_number = int(parent_match.group(1))
    try:
        from ghdag.forge import get_forge

        parent = get_forge().issue_get(parent_number, fields=["body"])
        parent_body = parent.get("body") or ""
        return parent_body if extract_sub_blocks(parent_body) else None
    except Exception as exc:
        logger.warning(
            "scope_coupling: could not read parent #%s body (%s: %s); treating the Issue "
            "as having no parent sub blocks. Check the forge token and rate limit.",
            parent_number,
            type(exc).__name__,
            exc,
        )
        return None


def _sibling_change_path_owners(body: str, target_repo: str) -> dict[str, int]:
    """Map change-table paths to the sub number that owns them in a milestone design."""
    from issuesmith.gate_rules.milestone_subdesign_rules import extract_sub_blocks

    parent_like = _body_with_sub_blocks(body)
    if not parent_like:
        return {}
    owners: dict[str, int] = {}
    for sub_num, block in extract_sub_blocks(parent_like):
        for path in change_paths_for_repo(block, target_repo or None):
            owners[path] = sub_num
    return owners


def _sibling_owner_sub(
    referrer: str,
    sibling_paths: dict[str, int],
    current_sub: int | None,
) -> int | None:
    owner = sibling_paths.get(referrer)
    if owner is None:
        return None
    if current_sub is not None and owner == current_sub:
        return None
    return owner


def check_paths_must_not_exist_contract(
    body: str,
    repo_path: Path,
    *,
    base_branch: str = "main",
) -> list[Violation]:
    """Reject ``paths_must_not_exist`` entries this Issue cannot satisfy (#4257).

    Each path is allowed when it appears as a deletion row in the change table,
    or when it is absent on the base branch checkout.
    """
    contract = _contract_or_empty(body)
    raw_paths = contract.get("paths_must_not_exist") or []
    must_not_exist = sorted(
        {str(p).strip() for p in raw_paths if str(p).strip()}
    )
    if not must_not_exist:
        return []

    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        metadata = {}
    target_repo = (metadata.get("target_repo") or "").strip()
    branch = str(metadata.get("base_branch") or base_branch).strip() or base_branch
    deleted = _deleted_paths_in_body(body, target_repo)

    violations: list[Violation] = []
    for path in must_not_exist:
        if path in deleted:
            continue
        if not _tracked_path_exists(repo_path, branch, path):
            continue
        violations.append(
            Violation(
                rule_id=PATHS_MUST_NOT_EXIST_RULE_ID,
                severity="fail",
                message=(
                    f"paths_must_not_exist lists `{path}` but this Issue does not "
                    "delete it and the path exists on the base branch"
                ),
                location=path,
                auto_fixable=False,
                fix_hint=(
                    "add a deletion row for this path in the change table, remove it "
                    "from paths_must_not_exist, or move it to a sibling sub-issue "
                    "that deletes it"
                ),
            )
        )
    return violations


# ---------------------------------------------------------------------------
# Deletion reference check: imports and string refs to deleted paths must stay in allow_paths.
# ---------------------------------------------------------------------------

DELETION_RULE_ID = "scope_coupling.deletion_reference_uncovered"

# Directories whose files break when a referenced file is deleted but are not covered by
# type checks / CI of the runtime code.
DELETION_SEARCH_DIRS: tuple[str, ...] = ("src", "tests", "scripts", "tools")
DELETION_SEARCH_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "setup.cfg",
    "ruff.toml",
    ".ruff.toml",
)


def _module_parts_from_path(path: str) -> tuple[str, ...]:
    """Return module name parts, stripping leading 'src' for src-layout repos."""
    parts = Path(path).with_suffix("").parts
    if parts and parts[0] == "src" and len(parts) >= 3:
        return parts[1:]
    return parts


def _deletion_search_pathspecs(
    deleted_path: str, repo_path: Path | None = None
) -> tuple[str, ...]:
    """Return grep pathspecs for a deleted path, including its parent directory."""
    parent = str(Path(deleted_path).parent)
    specs = list(DELETION_SEARCH_DIRS)
    if parent and parent not in (".", "") and parent not in specs:
        specs.append(parent)
    if repo_path is not None:
        for name in DELETION_SEARCH_FILES:
            if (repo_path / name).is_file():
                specs.append(name)
    return tuple(specs)


def _tracked_files(repo_path: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "ls-files", "-z"],
            capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        raise ScopeCheckUnavailable(f"git ls-files could not run in {repo_path}: {exc}") from exc
    if proc.returncode != 0:
        first = (proc.stderr or "").strip().splitlines()[:1]
        raise ScopeCheckUnavailable(
            f"git ls-files exited {proc.returncode} in {repo_path}"
            + (f": {first[0]}" if first else "")
        )
    return nul_fields(proc.stdout)


def _stem_is_unique_in_repo(stem: str, repo_path: Path) -> bool:
    """Return True if exactly one tracked file in repo_path has this stem."""
    return sum(1 for f in _tracked_files(repo_path) if Path(f).stem == stem) == 1


def _dirname_is_unique_in_repo(name: str, repo_path: Path) -> bool:
    """True when exactly one tracked file parent directory has basename ``name``."""
    parents = {str(Path(f).parent) for f in _tracked_files(repo_path)}
    return sum(1 for parent in parents if Path(parent).name == name) == 1


def _filename_is_unique_in_repo(name: str, repo_path: Path) -> bool:
    """Return True if exactly one tracked file in repo_path has this basename."""
    return sum(1 for f in _tracked_files(repo_path) if Path(f).name == name) == 1


def _deletion_search_key_kinds(
    path: str, repo_path: Path | None = None
) -> list[tuple[str, str]]:
    """Return ``(key, kind)`` pairs for a deleted path (duplicate keys removed, order preserved)."""
    name = Path(path).name
    if name in _IGNORE_FILENAMES:
        return []

    kinds: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(key: str, kind: str) -> None:
        if key not in seen:
            seen.add(key)
            kinds.append((key, kind))

    if _is_valid_key(name):
        if repo_path is None or _filename_is_unique_in_repo(name, repo_path):
            add(name, "name")

    parts = _module_parts_from_path(path)
    if len(parts) > 1:
        add(".".join(parts), "module")
        add(path, "path")
        raw_parts = Path(path).with_suffix("").parts
        if raw_parts and raw_parts[0] == "src" and len(parts) > 2:
            add(".".join(parts[:-1]), "parent_module")

    if Path(path).suffix == ".py" and repo_path is not None:
        stem = Path(path).stem
        if _is_valid_key(stem) and _stem_is_unique_in_repo(stem, repo_path):
            add(stem, "stem")
            stem_under = stem.replace("-", "_")
            if stem_under != stem:
                add(stem_under, "stem")

    return kinds


def _git_grep_lines(root: Path, pattern: str, pathspec: str) -> list[tuple[str, str]]:
    """Return ``(relative_path, line_body)`` from ``git grep -n --fixed-strings``."""
    cmd = ["git", "-C", str(root), "grep", "-n", "-z", "-I", "--fixed-strings", "-e", pattern]
    if pathspec:
        cmd.extend(["--", pathspec])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise ScopeCheckUnavailable(f"git grep could not run in {root}: {exc}") from exc
    if proc.returncode not in (0, 1):
        first = (proc.stderr or "").strip().splitlines()[:1]
        raise ScopeCheckUnavailable(
            f"git grep exited {proc.returncode} in {root}"
            + (f": {first[0]}" if first else "")
        )
    return grep_z_lines(proc.stdout)


def _deleted_parent_module(deleted_path: str) -> str:
    parts = _module_parts_from_path(deleted_path)
    if len(parts) <= 1:
        return parts[0] if parts else ""
    return ".".join(parts[:-1])


_DYNAMIC_IMPORT_FUNCS: tuple[str, ...] = ("spec_from_file_location",)


def _stem_import_list_pattern(key: str) -> re.Pattern[str]:
    escaped = re.escape(key)
    return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])")


def _stem_match_context(
    key: str,
    line: str,
    deleted_path: str,
    referrer_path: str,
) -> str | None:
    """Return stem reference context (import/file/dynamic) or None for non-references."""
    deleted = Path(deleted_path)
    deleted_dir = str(deleted.parent)
    referrer_dir = str(Path(referrer_path).parent)
    parent_module = _deleted_parent_module(deleted_path)
    escaped_key = re.escape(key)
    import_token = _stem_import_list_pattern(key)

    if deleted_dir == referrer_dir:
        if re.search(rf"(?<![A-Za-z0-9_])import\s+{escaped_key}\b", line):
            return "import"
        relative = re.search(r"from\s+\.\s+import\s+(.+)", line)
        if relative and import_token.search(relative.group(1)):
            return "import"

    from_match = re.search(r"from\s+([A-Za-z_][A-Za-z0-9_.]*)\s+import\s+(.+)", line)
    if from_match and from_match.group(1) == parent_module and import_token.search(from_match.group(2)):
        return "import"

    deleted_name = deleted.name
    if re.search(
        rf"(?<![A-Za-z0-9_.\-]){re.escape(deleted_name)}(?![A-Za-z0-9_])",
        line,
    ):
        return "file"
    if deleted_path in line:
        return "file"

    if any(fn in line for fn in _DYNAMIC_IMPORT_FUNCS):
        if re.search(rf"""['"]{escaped_key}['"]""", line):
            return "dynamic"
        if deleted_name in line or deleted_path in line:
            return "dynamic"

    return None


def _parent_module_imports_stem(parent: str, line: str, deleted_path: str) -> bool:
    """True when ``line`` imports the deleted module through its parent package (#6233).

    Matches ``from <parent> import <..stem..>`` and ``import <parent>.<stem>`` only, so
    importers of sibling modules under the same package are not treated as referrers.
    """
    stem = Path(deleted_path).stem
    escaped_parent = re.escape(parent)
    escaped_stem = re.escape(stem)
    if re.search(
        rf"(?<![A-Za-z0-9_.]){escaped_parent}\.{escaped_stem}(?![A-Za-z0-9_])", line
    ):
        return True
    from_match = re.search(r"from\s+([A-Za-z_][A-Za-z0-9_.]*)\s+import\s+(.+)", line)
    if from_match and from_match.group(1) == parent:
        return _stem_import_list_pattern(stem).search(from_match.group(2)) is not None
    return False


def _key_matches_line(key: str, kind: str, line: str) -> bool:
    if kind == "path":
        return True
    escaped = re.escape(key)
    if kind in ("module", "parent_module"):
        pattern = rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"
    elif kind == "name":
        pattern = rf"(?<![A-Za-z0-9_.\-]){escaped}(?![A-Za-z0-9_])"
    elif kind == "stem":
        pattern = rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"
    elif kind == "dir":
        pattern = rf"(?<![A-Za-z0-9_.\-]){escaped}(?![A-Za-z0-9_\-])"
    else:
        return False
    return re.search(pattern, line) is not None


def _out_of_scope_paths(body: str) -> str:
    """Body text under the language pack's out-of-scope heading, or empty."""
    heading = get_config().language.out_of_scope_heading
    return get_section(body, heading) or ""


def _referrer_out_of_scope(rel_path: str, out_of_scope_body: str) -> bool:
    return bool(out_of_scope_body and rel_path in out_of_scope_body)


def _deleted_dir_keys(
    deleted: list[str], repo_path: Path
) -> dict[str, list[tuple[str, str]]]:
    """Map representative deleted path to dir-name keys for wholly removed directories."""
    if not deleted:
        return {}
    deleted_set = set(deleted)
    tracked = _tracked_files(repo_path)
    if not tracked:
        return {}

    candidates: set[str] = set()
    for path in deleted:
        parent = Path(path).parent
        while str(parent) not in (".", ""):
            candidates.add(parent.as_posix())
            parent = parent.parent

    result: dict[str, list[tuple[str, str]]] = {}
    for directory in candidates:
        if "/" not in directory:
            continue
        prefix = directory + "/"
        under = [f for f in tracked if f.startswith(prefix)]
        if not under or not all(f in deleted_set for f in under):
            continue
        name = Path(directory).name
        if not _is_valid_key(name) or not _dirname_is_unique_in_repo(name, repo_path):
            continue
        rep = next(p for p in deleted if p.startswith(prefix))
        result.setdefault(rep, []).append((name, "dir"))
    return result


def _deleted_paths(body: str, target_repo: str) -> list[str]:
    # Same change-type vocabulary as scope_size (host config may add its own delete words).
    delete_words = [w.lower() for w in get_config().scope_size.delete_words]
    paths: list[str] = []
    for repo, path, change_type in extract_change_table_rows(body):
        if repo and target_repo and repo != target_repo:
            continue
        ct_lower = change_type.lower()
        if any(w in ct_lower for w in delete_words) and path not in paths:
            paths.append(path)
    return paths


def _deletion_hits(
    body: str,
    allow_paths: list[str],
    repo_path: Path,
) -> tuple[
    dict[str, list[tuple[str, str, str, str]]],
    dict[str, list[tuple[str, int]]],
]:
    """Map each deleted path to uncovered referrers and sibling-owned referrers."""
    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        metadata = {}
    target_repo = (metadata.get("target_repo") or "").strip()
    deleted = _deleted_paths(body, target_repo)
    if not deleted:
        return {}, {}

    contract = _contract_or_empty(body)
    must_not_exist = sorted(
        {str(p).strip() for p in (contract.get("paths_must_not_exist") or []) if str(p).strip()}
    )
    covered = list(allow_paths) + must_not_exist
    sibling_paths = _sibling_change_path_owners(body, target_repo)
    current_sub = _current_sub_number(body)

    out_of_scope_body = _out_of_scope_paths(body)
    dir_keys_by_rep = _deleted_dir_keys(deleted, repo_path)

    uncovered: dict[str, list[tuple[str, str, str, str]]] = {}
    sibling_handled: dict[str, list[tuple[str, int]]] = {}

    def record_hit(
        path: str,
        by_referrer: dict[str, tuple[str, str, str, str]],
        by_sibling: dict[str, tuple[str, int]],
        rel_path: str,
        key: str,
        kind: str,
        line: str,
    ) -> None:
        if rel_path in deleted or _in_allow_paths(rel_path, covered):
            return
        if _referrer_out_of_scope(rel_path, out_of_scope_body):
            return
        if not _key_matches_line(key, kind, line):
            return
        effective_kind = kind
        if kind == "parent_module":
            if not _parent_module_imports_stem(key, line, path):
                return
            effective_kind = "module"
        if kind == "stem":
            stem_context = _stem_match_context(key, line, path, rel_path)
            if stem_context is None:
                return
            effective_kind = f"stem:{stem_context}"
        owner_sub = _sibling_owner_sub(rel_path, sibling_paths, current_sub)
        if owner_sub is not None:
            if rel_path not in by_sibling:
                by_sibling[rel_path] = (rel_path, owner_sub)
            return
        if rel_path not in by_referrer:
            by_referrer[rel_path] = (rel_path, key, effective_kind, line)

    for path in deleted:
        by_referrer: dict[str, tuple[str, str, str, str]] = {}
        by_sibling: dict[str, tuple[str, int]] = {}
        for key, kind in _deletion_search_key_kinds(path, repo_path):
            for d in _deletion_search_pathspecs(path, repo_path):
                for rel_path, line in _git_grep_lines(repo_path, key, d):
                    record_hit(path, by_referrer, by_sibling, rel_path, key, kind, line)
        for key, kind in dir_keys_by_rep.get(path, []):
            for rel_path, line in _git_grep_lines(repo_path, key, ""):
                record_hit(path, by_referrer, by_sibling, rel_path, key, kind, line)
        if by_referrer:
            uncovered[path] = sorted(by_referrer.values(), key=lambda row: row[0])
        if by_sibling:
            sibling_handled[path] = sorted(by_sibling.values(), key=lambda row: row[0])
    return uncovered, sibling_handled


def uncovered_deletion_references(
    body: str,
    allow_paths: list[str],
    repo_path: Path,
) -> dict[str, list[str]]:
    """Map each deleted path to its referrers outside ``allow_paths`` / ``paths_must_not_exist``.

    For every change-table row whose change type matches ``scope_size.delete_words``, ``git grep``
    the base checkout at ``repo_path`` under :data:`DELETION_SEARCH_DIRS`, the deleted file's
    parent and the root-level :data:`DELETION_SEARCH_FILES` for the file name, stem and module
    name, then re-check each matching line with kind-specific boundary rules.
    Deleted paths without uncovered referrers are omitted.
    """
    hits, _sibling = _deletion_hits(body, allow_paths, repo_path)
    return {
        path: [referrer for referrer, _key, _kind, _line in rows]
        for path, rows in hits.items()
    }


def _deletion_violations(
    hits: dict[str, list[tuple[str, str, str, str]]],
    sibling_handled: dict[str, list[tuple[str, int]]] | None = None,
    *,
    out_of_scope_heading: str | None = None,
) -> list[Violation]:
    violations: list[Violation] = []
    sibling_handled = sibling_handled or {}
    for path, rows in hits.items():
        files = [referrer for referrer, _key, _kind, _line in rows]
        detail_lines = "\n".join(
            f"- {referrer}: {kind} `{key}` → {line.strip()[:120]}"
            for referrer, key, kind, line in rows
        )
        sibling_lines = sibling_handled.get(path) or []
        sibling_note = ""
        if sibling_lines:
            sibling_note = (
                "\nSibling sub handles (do not add to paths_must_not_exist on this Issue):\n"
                + "\n".join(
                    f"- `{referrer}` — sibling sub #{sub_num} handles it"
                    for referrer, sub_num in sibling_lines
                )
            )
        oos_heading = out_of_scope_heading or get_config().language.out_of_scope_heading
        oos_note = (
            f"\nTo keep a reference, add its file path to the `{oos_heading}` section "
            "in the Issue body."
        )
        violations.append(
            Violation(
                rule_id=DELETION_RULE_ID,
                severity="fail",
                message=(
                    f"files referencing deleted `{path}` are in neither allow_paths nor "
                    "paths_must_not_exist: " + ", ".join(files)
                    + sibling_note
                ),
                location=path,
                auto_fixable=False,
                fix_hint=(
                    "add them to allow_paths (to update the reference) or paths_must_not_exist "
                    "(to delete the referrer too):\n"
                    + _yaml_list(files)
                    + "\n"
                    + detail_lines
                    + sibling_note
                    + oos_note
                ),
            )
        )
    return violations


def deletion_references_checked(body: str) -> dict[str, list[str]]:
    """Like :func:`deletion_references_for_body` but raises when the check cannot run.

    Raises :class:`ScopeCheckUnavailable` when the root is ``None`` and the body has
    deleted paths, or when git fails. Returns ``{}`` when there is nothing to check.
    """
    cfg = get_config()
    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        return {}
    allow_paths = parse_allow_paths(metadata)
    if not allow_paths:
        return {}
    root = resolve_scope_root(metadata, cfg)
    if root is None:
        target_repo = (metadata.get("target_repo") or "").strip()
        if _deleted_paths(body, target_repo):
            raise ScopeCheckUnavailable(
                f"no clone for {target_repo!r} under {cfg.paths.external_dir}"
            )
        return {}
    return uncovered_deletion_references(body, allow_paths, root)


def deletion_references_for_body(body: str) -> dict[str, list[str]]:
    """Resolve allow_paths / base checkout from ``body`` and run the deletion reference check.

    Used at dispatch time and after a dependency merges.
    Returns ``{}`` when the body has no allow_paths, or when the check cannot run
    (logged as a warning).
    """
    try:
        return deletion_references_checked(body)
    except ScopeCheckUnavailable as exc:
        logger.warning(
            "scope_coupling: deletion reference check skipped (%s); "
            "clone the target repo under the external dir and make sure git can read it.",
            exc.reason,
        )
        return {}


def format_deletion_references(refs: dict[str, list[str]], lead: str) -> str:
    """Markdown for Issue comments: ``lead`` + referrer list per deleted path."""
    blocks: list[str] = []
    for path, files in refs.items():
        lines = [f"{lead}the following files reference deleted `{path}`:"]
        lines.extend(f"- `{f}`" for f in files)
        blocks.append("\n".join(lines))
    blocks.append("Add them to `allow_paths` or `paths_must_not_exist`.")
    return "\n\n".join(blocks)


def _has_deletion_work(body: str) -> bool:
    """True when the body has deletion rows or ``paths_must_not_exist`` entries."""
    try:
        metadata = parse_issue_metadata(body)
    except Exception:
        metadata = {}
    target_repo = (metadata.get("target_repo") or "").strip()
    if _deleted_paths(body, target_repo):
        return True
    raw = _contract_or_empty(body).get("paths_must_not_exist") or []
    return any(str(p).strip() for p in raw)


def _unavailable_violation(rule_id: str, message: str, fix_hint: str) -> Violation:
    return Violation(
        rule_id=rule_id,
        severity="warn",
        message=message,
        location=None,
        auto_fixable=False,
        fix_hint=fix_hint,
    )


class ScopeCouplingRules:
    def check(self, body: str, labels: list[str]) -> list[Violation]:
        cfg = get_config()
        try:
            metadata = parse_issue_metadata(body)
        except Exception:
            return []

        allow_paths = parse_allow_paths(metadata)
        if not allow_paths:
            return []

        root = resolve_scope_root(metadata, cfg)
        if root is None:
            if not _has_deletion_work(body):
                return []
            target_repo = (metadata.get("target_repo") or "").strip()
            return [
                _unavailable_violation(
                    "scope_coupling.root_unavailable",
                    "deletion references were not checked: no clone for "
                    f"{target_repo!r} under {cfg.paths.external_dir}",
                    "clone the target repo into .claude/external/<repo> "
                    "(same layout P0 uses) and re-run the gate",
                )
            ]

        violations: list[Violation] = []
        unavailable: list[str] = []
        try:
            hits, sibling = _deletion_hits(body, allow_paths, root)
            violations.extend(
                _deletion_violations(
                    hits,
                    sibling,
                    out_of_scope_heading=cfg.language.out_of_scope_heading,
                )
            )
        except ScopeCheckUnavailable as exc:
            unavailable.append(f"deletion references: {exc.reason}")
        try:
            violations.extend(check_paths_must_not_exist_contract(body, root))
        except ScopeCheckUnavailable as exc:
            unavailable.append(f"paths_must_not_exist: {exc.reason}")
        if unavailable:
            violations.append(
                _unavailable_violation(
                    "scope_coupling.git_unavailable",
                    "scope coupling was not fully checked because git could not read "
                    f"{root}: " + "; ".join(unavailable),
                    "make sure the target clone is a git repository with a commit "
                    "and re-run the gate",
                )
            )
        return violations


GATE_REGISTRY["scope_coupling"] = ScopeCouplingRules
