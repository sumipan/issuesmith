"""Declarative step tier: design_doc (issue body) or pr_diff (PR metrics)."""

from __future__ import annotations

import json
import sys

from issuesmith.cli_errors import ContractParser, fail
from issuesmith.config import ConfigError, get_config
from issuesmith.errors import InvalidValueError, IssuesmithError


def design_doc_tier(body: str) -> str:
    """Return heavy when the body looks like a design doc, else light."""
    sections = get_config().sections
    background = f"## {sections['background']}"
    design = f"## {sections['design']}"
    if background in body or design in body:
        return "heavy"
    return "light"


def pr_diff_tier(
    pr_diff_lines: int,
    unchecked_ac_count: int,
    gates_pass: bool,
    *,
    light_max_diff_lines: int = 200,
) -> str:
    """Return light when diff and AC gates are within configured thresholds."""
    if (
        pr_diff_lines < light_max_diff_lines
        and unchecked_ac_count == 0
        and gates_pass
    ):
        return "light"
    return "heavy"


def determine_tier(
    step_id: str,
    *,
    body: str | None = None,
    pr_diff_lines: int | None = None,
    unchecked_ac_count: int | None = None,
    gates_pass: bool | None = None,
) -> str:
    """Resolve tier for ``step_id`` from config declaration and inputs."""
    cfg = get_config()
    step = cfg.steps.get(step_id)
    if step is None or step.tier is None:
        raise ConfigError(f"steps.{step_id}.tier is not declared")
    tier_cfg = step.tier
    if tier_cfg.kind == "design_doc":
        if body is None:
            raise ValueError("body is required for design_doc tier")
        return design_doc_tier(body)
    if pr_diff_lines is None or unchecked_ac_count is None or gates_pass is None:
        raise ValueError("pr_diff metrics are required for pr_diff tier")
    return pr_diff_tier(
        pr_diff_lines,
        unchecked_ac_count,
        gates_pass,
        light_max_diff_lines=tier_cfg.light_max_diff_lines,
    )


def _parse_gates_pass(raw: str) -> bool:
    return raw.lower() in ("true", "1", "yes")


def tier_payload(
    step_id: str,
    *,
    issue: int | None = None,
    body_file: str | None = None,
    diff_lines: int | None = None,
    unchecked_ac: int | None = None,
    gates_pass: bool | None = None,
) -> dict[str, str]:
    """Return ``{"step_id", "tier"}`` for ``step_id`` from its declared tier kind."""
    step = get_config().steps.get(step_id)
    if step is None or step.tier is None:
        raise IssuesmithError(
            f"tier: steps.{step_id}.tier is not declared",
            code="NOT_FOUND",
            hint=f"declare steps.{step_id}.tier in issuesmith.yaml",
        )
    tier_cfg = step.tier
    if tier_cfg.kind == "design_doc":
        if diff_lines is not None or unchecked_ac is not None or gates_pass is not None:
            raise InvalidValueError(
                f"tier: steps.{step_id}.tier is design_doc; diff_lines, unchecked_ac and "
                "gates_pass do not apply",
                hint="pass exactly one of issue or body_file",
            )
        if (issue is None) == (body_file is None):
            raise InvalidValueError(
                f"tier: {step_id} needs exactly one of issue or body_file",
                hint="pass exactly one of issue or body_file",
            )
        if issue is not None:
            from ghdag.forge import get_forge

            body = get_forge().issue_get(issue, fields=["body"])["body"]
        else:
            assert body_file is not None
            try:
                with open(body_file, encoding="utf-8") as fh:
                    body = fh.read()
            except FileNotFoundError:
                raise IssuesmithError(
                    f"tier: body file {body_file!r} does not exist",
                    code="NOT_FOUND",
                    hint="pass an existing file to --body-file",
                ) from None
            except (OSError, UnicodeDecodeError) as exc:
                raise IssuesmithError(
                    f"tier: cannot read body file {body_file!r}: {exc}",
                    code="FAILED",
                    hint="check that --body-file is a readable UTF-8 text file",
                ) from exc
        return {"step_id": step_id, "tier": design_doc_tier(body)}
    if issue is not None or body_file is not None:
        raise InvalidValueError(
            f"tier: steps.{step_id}.tier is pr_diff; issue and body_file do not apply",
            hint="pass diff_lines, unchecked_ac and gates_pass",
        )
    if diff_lines is None or unchecked_ac is None or gates_pass is None:
        raise InvalidValueError(
            f"tier: {step_id} needs diff_lines, unchecked_ac and gates_pass",
            hint="pass diff_lines, unchecked_ac and gates_pass",
        )
    return {
        "step_id": step_id,
        "tier": pr_diff_tier(
            diff_lines,
            unchecked_ac,
            gates_pass,
            light_max_diff_lines=tier_cfg.light_max_diff_lines,
        ),
    }


def _emit(result: dict[str, str], as_json: bool) -> None:
    print(json.dumps(result) if as_json else result["tier"])


def main(step_id: str, argv: list[str] | None = None) -> int:
    cfg = get_config()
    step = cfg.steps.get(step_id)
    if step is None or step.tier is None:
        print(f"tier: steps.{step_id}.tier is not declared", file=sys.stderr)
        return 2
    tier_cfg = step.tier
    args_list = list(argv or [])

    try:
        if tier_cfg.kind == "design_doc":
            parser = ContractParser(command=f"tier {step_id}")
            group = parser.add_mutually_exclusive_group(required=True)
            group.add_argument("--issue", type=int, help="GitHub issue number")
            group.add_argument("--body-file", help="Path to issue body text file")
            parser.add_argument("--json", action="store_true")
            args = parser.parse_args(args_list)
            _emit(tier_payload(step_id, issue=args.issue, body_file=args.body_file), args.json)
            return 0

        parser = ContractParser(command=f"tier {step_id}")
        parser.add_argument("--diff-lines", type=int, required=True)
        parser.add_argument("--unchecked-ac", type=int, required=True)
        parser.add_argument("--gates-pass", required=True)
        parser.add_argument("--json", action="store_true")
        if any(a == "--p2-all-pass" or a.startswith("--p2-all-pass=") for a in args_list):
            return fail(
                "UNKNOWN_ARGUMENT",
                "tier: --p2-all-pass was removed",
                "use --gates-pass <true|false> instead",
            )
        args = parser.parse_args(args_list)
        _emit(
            tier_payload(
                step_id,
                diff_lines=args.diff_lines,
                unchecked_ac=args.unchecked_ac,
                gates_pass=_parse_gates_pass(args.gates_pass),
            ),
            args.json,
        )
        return 0
    except IssuesmithError as err:
        return fail(err.code, err.message, err.hint)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
