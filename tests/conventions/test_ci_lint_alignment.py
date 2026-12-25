import shutil
from pathlib import Path

import yaml

_CI_REL = Path(".github") / "workflows" / "ci.yml"
_CHECKS_REL = Path(".issuesmith") / "checks.yaml"
_SKIPPED_PREFIXES = ("pip ", "pytest")


def ci_check_commands(ci_yml: Path) -> list[str]:
    data = yaml.safe_load(ci_yml.read_text(encoding="utf-8"))
    commands = []
    for step in data["jobs"]["lint-and-test"]["steps"]:
        run = step.get("run")
        if not run:
            continue
        run = run.strip()
        if run.startswith(_SKIPPED_PREFIXES):
            continue
        commands.append(run)
    return commands


def line_lint_commands(checks_yml: Path) -> list[str]:
    data = yaml.safe_load(checks_yml.read_text(encoding="utf-8"))
    command = data["lint"]["command"]
    if len(command) == 3 and command[0] == "sh" and command[1] == "-c":
        return [part.strip() for part in command[2].split("&&")]
    return [" ".join(command)]


def missing_lint_commands(ci_yml: Path, checks_yml: Path) -> list[str]:
    present = set(line_lint_commands(checks_yml))
    return [cmd for cmd in ci_check_commands(ci_yml) if cmd not in present]


def test_ci_check_commands_are_known(pytestconfig):
    commands = ci_check_commands(pytestconfig.rootpath / _CI_REL)
    for expected in ("ruff check src/", "lint-imports", "mypy src/issuesmith/"):
        assert expected in commands


def test_line_lint_runs_every_ci_check_command(pytestconfig):
    root = pytestconfig.rootpath
    missing = missing_lint_commands(root / _CI_REL, root / _CHECKS_REL)
    assert missing == [], f"line lint is missing CI commands: {', '.join(missing)}"


def test_missing_lint_command_is_reported(pytestconfig, tmp_path):
    root = pytestconfig.rootpath
    ci_copy = tmp_path / "ci.yml"
    checks_copy = tmp_path / "checks.yaml"
    shutil.copyfile(root / _CI_REL, ci_copy)
    shutil.copyfile(root / _CHECKS_REL, checks_copy)
    data = yaml.safe_load(checks_copy.read_text(encoding="utf-8"))
    data["lint"]["command"] = ["sh", "-c", "ruff check src/ && mypy src/issuesmith/"]
    checks_copy.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert missing_lint_commands(ci_copy, checks_copy) == ["lint-imports"]
