import subprocess
import sys

from issuesmith.cli_errors import fail
from issuesmith.config import IssuesmithConfig, get_config


def _ready_labels(cfg: IssuesmithConfig) -> frozenset[str]:
    return frozenset(
        f"{cfg.label_namespace}:{phase.name}-ready" for phase in cfg.phases
    )


def _blocked_ready_label_in_argv(
    argv: list[str], ready_labels: frozenset[str]
) -> str | None:
    for i, arg in enumerate(argv):
        label: str | None = None
        if arg == "--add-label" and i + 1 < len(argv):
            label = argv[i + 1]
        elif arg.startswith("--add-label="):
            label = arg[len("--add-label=") :]
        if label:
            for part in label.split(","):
                if part.strip() in ready_labels:
                    return part.strip()
    return None


def _explicit_issue_create_repo(argv: list[str]) -> str | None:
    """Return the --repo value on `issue create`, or None when omitted."""
    if len(argv) < 2 or argv[0] != "issue" or argv[1] != "create":
        return None
    for i, arg in enumerate(argv):
        if arg == "--repo" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--repo="):
            return arg[len("--repo=") :]
    return None


def _issue_create_target(argv: list[str], configured_repo: str) -> str | None:
    """Return a disallowed --repo value for `issue create`, else None."""
    explicit = _explicit_issue_create_repo(argv)
    if explicit is None:
        return None
    return None if explicit == configured_repo else explicit


def _inject_issue_create_repo(argv: list[str], configured_repo: str) -> list[str]:
    """Ensure `issue create` passes --repo configured_repo when --repo is omitted."""
    if len(argv) < 2 or argv[0] != "issue" or argv[1] != "create":
        return argv
    if _explicit_issue_create_repo(argv) is not None:
        return argv
    return [*argv, "--repo", configured_repo]


def _wants_not_found_hint(stderr: str) -> bool:
    lines = stderr.splitlines()
    if any(line.startswith("hint:") for line in lines):
        return False
    return any(
        line.startswith("error[GITHUB_API_ERROR]:") and "not found" in line.lower()
        for line in lines
    )


def main() -> None:
    cfg = get_config()
    argv = sys.argv[1:]
    blocked = _blocked_ready_label_in_argv(argv, _ready_labels(cfg))
    if blocked is not None:
        raise SystemExit(
            fail(
                "INVALID_VALUE",
                f"Direct addition of ready label {blocked!r} is prohibited.",
                "Use `python3 -m issuesmith queue enqueue` instead.",
            )
        )
    target = _issue_create_target(argv, cfg.repo)
    if target is not None:
        raise SystemExit(
            fail(
                "INVALID_VALUE",
                f"Issue creation is allowed only in the configured repository ({cfg.repo})."
                f" Got --repo {target}",
                f"Pass --repo {cfg.repo} or omit --repo.",
            )
        )
    argv = _inject_issue_create_repo(argv, cfg.repo)
    completed = subprocess.run(
        [sys.executable, "-m", "ghdag.github_cli", *argv],
        check=False,
        stderr=subprocess.PIPE,
        text=True,
    )
    stderr = completed.stderr or ""
    if stderr:
        sys.stderr.write(stderr)
    if completed.returncode != 0 and _wants_not_found_hint(stderr):
        sys.stderr.write(
            "hint: check the Issue or pull request number; "
            f"gh uses {cfg.repo} unless --repo is given\n"
        )
    sys.exit(completed.returncode)


if __name__ == "__main__":
    main()
