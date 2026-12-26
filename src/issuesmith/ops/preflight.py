#!/usr/bin/env python3
"""**Runtime environment** health check to run before driving the issuesmith pipeline.

A **runtime check**, as opposed to the (static) template render tests. Exits 1
unless all checks pass. Independently of template / yml changes, it verifies
that the environment where ghdag actually runs (SHR / dag-runner / ghdag_runner)
is not broken.

Checks include: installed ghdag version, upstream API names issuesmith uses at
runtime, shell command adapter registration, agent skill manifests, and config
gate chains.

Past incident: pip resolve read a stale egg-info and kept downgrading ghdag to
v0.15.0; ShellAdapter disappeared and every SHR dispatch failed. Template render
tests could never have caught it.

After changing workflows/issuesmith/*, pyproject.toml, or the DAG hook of your
deployment, run this script in the real Python environment and confirm exit 0
before merging.
"""
from __future__ import annotations

import importlib
import json
import sys
from typing import Any, Callable

import yaml

# ghdag names issuesmith reaches at runtime through getattr(..., None) or late imports, so a
# missing name would not fail at import time. Kept in sync with
# tests/conventions/test_required_upstream_apis_exist.py.
REQUIRED_UPSTREAM_APIS: tuple[tuple[str, str, str | None], ...] = (
    ("ghdag.quota", "QuotaGate", "read_state"),
    ("ghdag.quota", "QuotaGate", "modify"),
    ("ghdag.forge", "GitHubClient", "graphql"),
    ("ghdag.dag", "plan_recover", None),
    ("ghdag.forge", "get_forge", None),
)


def missing_upstream_apis(
    required: tuple[tuple[str, str, str | None], ...] = REQUIRED_UPSTREAM_APIS,
    *,
    resolver: Callable[[str], Any] = importlib.import_module,
) -> list[str]:
    """Return dotted names from *required* that the installed ghdag does not provide."""
    missing: list[str] = []
    for module, name, attr in required:
        dotted = f"{module}.{name}" + (f".{attr}" if attr else "")
        try:
            obj = getattr(resolver(module), name)
        except (ImportError, AttributeError):
            missing.append(dotted)
            continue
        if attr and not hasattr(obj, attr):
            missing.append(dotted)
    return missing


def _check_upstream_apis() -> tuple[bool, str]:
    missing = missing_upstream_apis()
    if missing:
        return False, (
            f"upstream_apis: missing: {', '.join(missing)} "
            "(install a ghdag version that provides these names)"
        )
    return True, "upstream_apis: ok"


def _check_installed_ghdag() -> tuple[bool, str]:
    try:
        import ghdag  # noqa: F401
    except ImportError as e:
        return False, f"cannot import ghdag: {e}"

    try:
        from importlib.metadata import version as _pkg_version
        actual = _pkg_version("ghdag")
    except Exception as e:
        return False, f"importlib.metadata.version('ghdag') failed: {e}"

    return True, f"installed ghdag: v{actual}"


def _check_shell_adapter() -> tuple[bool, str]:
    try:
        from ghdag import GhdagError
        from ghdag.pipeline import get_command_adapter
    except ImportError as e:
        return False, f"failed to import ghdag.pipeline.get_command_adapter: {e}"

    try:
        adapter = get_command_adapter("shell")
    except (GhdagError, ValueError) as e:
        return False, (
            f"get_command_adapter('shell') failed: {e}\n"
            "  Fix: install a ghdag version that provides get_command_adapter('shell')"
        )
    return True, f"shell adapter OK: {type(adapter).__name__}"


def _parse_skill_frontmatter(text: str) -> dict | None:
    """Parse the ---delimited frontmatter at the top of SKILL.md; None if malformed."""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    try:
        data = yaml.safe_load(text[4:end])
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _check_agent_skill_manifests() -> tuple[bool, str]:
    """Validate the agent skills manifests Codex scans at session initialization.

    A single malformed SKILL.md (missing frontmatter, empty name/description) makes
    the whole design role Codex session fail to start, even for unrelated Issues (#2523).
    """
    from issuesmith.config import get_config

    skills_dir = get_config().paths.agent_skills
    if not skills_dir.is_dir():
        return True, f"agent skills: no directory (skipped): {skills_dir}"

    bad: list[str] = []
    for manifest in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            text = manifest.read_text(encoding="utf-8")
        except OSError as exc:
            bad.append(f"{manifest}: read failed: {exc}")
            continue
        fm = _parse_skill_frontmatter(text)
        if fm is None:
            bad.append(f"{manifest}: frontmatter missing or invalid YAML")
            continue
        name = fm.get("name")
        description = fm.get("description")
        if not (isinstance(name, str) and name.strip()):
            bad.append(f"{manifest}: name is empty")
        if not (isinstance(description, str) and description.strip()):
            bad.append(f"{manifest}: description is empty")
    if bad:
        return False, "invalid agent skills manifest (the Codex design role fails to start): " + "; ".join(bad)
    return True, f"agent skills: every SKILL.md manifest in {skills_dir} OK"


def _check_advance_when() -> tuple[bool, str]:
    """Check that all phase advance_when predicates resolve."""
    try:
        from issuesmith.config import get_config
        from issuesmith.ops.doctor import advance_when_report

        cfg = get_config()
        report = advance_when_report(cfg.phases)
        ok = report == "advance_when: ok"
        return ok, report
    except Exception as exc:
        return False, f"advance_when: FAIL ({exc})"


def _check_step_modules() -> tuple[bool, str]:
    try:
        from issuesmith.config import get_config

        cfg = get_config()
        problems: list[str] = []
        for step_id, step in cfg.steps.items():
            mod_name = (step.module or "").strip()
            if not mod_name:
                continue
            try:
                mod = importlib.import_module(mod_name)
            except Exception as exc:
                problems.append(f"{step_id}: {mod_name} ({exc})")
                continue
            run_fn = getattr(mod, "run", None)
            if not callable(run_fn):
                problems.append(f"{step_id}: {mod_name} (run not callable)")
        if problems:
            return False, "step_modules: FAIL " + "; ".join(problems)
        return True, "step_modules: ok"
    except Exception as exc:
        return False, f"step_modules: FAIL (error: {exc})"


def _check_requires_chain() -> tuple[bool, str]:
    """Check that all step requires declarations reference known gate ids."""
    from issuesmith.config import ConfigError

    try:
        from issuesmith.config import get_config
        from issuesmith.ops.doctor import requires_chain_report
        cfg = get_config()
        report = requires_chain_report(cfg.steps)
        ok = report == "requires_chain: ok"
        return ok, report
    except ConfigError as exc:
        missing = str(exc)
        return False, f"requires_chain: FAIL {missing}"
    except Exception as exc:
        return False, f"requires_chain: FAIL (error: {exc})"


_PREFLIGHT_CHECKS = (
    _check_installed_ghdag,
    _check_upstream_apis,
    _check_shell_adapter,
    _check_agent_skill_manifests,
    _check_requires_chain,
    _check_advance_when,
    _check_step_modules,
)


def _check_item_name(fn: Callable[..., tuple[bool, str]]) -> str:
    name = fn.__name__
    if name.startswith("_check_"):
        return name[len("_check_") :]
    return name


def payload() -> list[dict[str, object]]:
    """Run every preflight check and return one row per check."""
    rows: list[dict[str, object]] = []
    for fn in _PREFLIGHT_CHECKS:
        ok, msg = fn()
        rows.append({"name": _check_item_name(fn), "ok": ok, "detail": msg})
    return rows


def main(*, as_json: bool = False) -> int:
    rows = payload()
    failures = [str(row["detail"]) for row in rows if not row["ok"]]

    if as_json:
        print(json.dumps(rows))
    else:
        print("=== issuesmith preflight ===")
        for row in rows:
            prefix = "OK " if row["ok"] else "FAIL "
            print(prefix + str(row["detail"]))
        print()
        if failures:
            print(f"=== PREFLIGHT FAILED ({len(failures)} item(s)) ===")
        else:
            print("=== PREFLIGHT PASSED ===")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
