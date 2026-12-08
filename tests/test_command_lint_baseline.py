"""Declared lint command with SARIF baseline (refs #8435)."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.worktree import WORKTREE_GATES


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )


def _setup_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin"
    clone = tmp_path / "clone"
    origin.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "T")
    (origin / "README.md").write_text("init\n", encoding="utf-8")
    _git(origin, "add", "README.md")
    _git(origin, "commit", "-m", "init")
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "T")
    _git(clone, "remote", "set-url", "origin", str(origin))
    return origin, clone


def _write_checks(worktree: Path, data: dict) -> None:
    path = worktree / ".issuesmith/checks.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _load_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(yaml.safe_dump({"repo": "example/repo"}), encoding="utf-8")
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()


def _install_sarif_writer(tmp_path: Path, name: str = "sarif.sh") -> Path:
    bindir = tmp_path / "tools"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            mkdir -p reports
            python3 - "$PWD" <<'PY'
            import json, sys
            from pathlib import Path
            root = Path(sys.argv[1])
            rel = "pkg/mod.py"
            uri = (root / rel).resolve().as_uri()
            lines = (root / rel).read_text(encoding="utf-8").splitlines()
            rules = []
            for i, line in enumerate(lines, start=1):
                if line.strip().startswith("import json"):
                    rules.append(("R1", i, "json unused"))
                if line.strip().startswith("import os"):
                    rules.append(("R2", i, "os unused"))
            results = []
            for rule_id, line, msg in rules:
                results.append({
                    "ruleId": rule_id,
                    "level": "error",
                    "message": {"text": msg},
                    "locations": [{
                        "physicalLocation": {
                            "artifactLocation": {"uri": uri},
                            "region": {"startLine": line, "startColumn": 1},
                        },
                    }],
                })
            doc = {
                "version": "2.1.0",
                "runs": [{"results": results}],
            }
            Path("reports/out.sarif").write_text(
                json.dumps(doc), encoding="utf-8"
            )
            PY
            exit 1
            """
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return bindir


def _checks_with_sarif(command: list[str]) -> dict:
    return {
        "lint": {
            "command": command,
            "report": "sarif",
            "report_path": "reports/out.sarif",
        },
    }


@pytest.fixture()
def sarif_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin, clone = _setup_repo(tmp_path)
    base_pkg = origin / "pkg"
    base_pkg.mkdir()
    (base_pkg / "mod.py").write_text("import json\n\ndef f() -> None:\n    pass\n", encoding="utf-8")
    _git(origin, "add", "pkg/mod.py")
    _git(origin, "commit", "-m", "base pkg")
    _git(clone, "fetch", "origin")
    _git(clone, "reset", "--hard", "origin/main")
    return origin, clone


def test_sarif_baseline_filters_preexisting_violation(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-1 — SARIF lint skips violations already on the base ref."""
    _origin, clone = sarif_repo
    tools = _install_sarif_writer(tmp_path)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(tools / "sarif.sh")]))
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    assert gate.check("", []) == []


def test_sarif_new_result_reports_only_new_one(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-2 — only branch-new SARIF results appear in the failure message."""
    _origin, clone = sarif_repo
    mod = clone / "pkg/mod.py"
    mod.write_text("import os\n" + mod.read_text(encoding="utf-8"), encoding="utf-8")
    _git(clone, "add", "pkg/mod.py")
    _git(clone, "commit", "-m", "add unused os")
    tools = _install_sarif_writer(tmp_path)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(tools / "sarif.sh")]))
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    msg = violations[0].message
    assert "pkg/mod.py" in msg
    assert "R2" in msg
    assert "os unused" in msg
    assert "json unused" not in msg


def test_sarif_preexisting_results_pass_even_when_lines_shift(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-1 — line moves do not re-report base-keyed SARIF violations."""
    _origin, clone = sarif_repo
    mod = clone / "pkg/mod.py"
    mod.write_text("# header\n" + mod.read_text(encoding="utf-8"), encoding="utf-8")
    _git(clone, "add", "pkg/mod.py")
    _git(clone, "commit", "-m", "shift lines")
    tools = _install_sarif_writer(tmp_path)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(tools / "sarif.sh")]))
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    assert gate.check("", []) == []


def test_sarif_absolute_file_uris_compare_across_worktrees(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-3 — file:// SARIF URIs normalize to worktree-relative paths."""
    _origin, clone = sarif_repo
    tools = _install_sarif_writer(tmp_path)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(tools / "sarif.sh")]))
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    assert gate.check("", []) == []


def test_sarif_baseline_unavailable_fails_closed(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-4 — when baseline cannot run, violations note baseline unavailable."""
    _origin, clone = sarif_repo
    mod = clone / "pkg/mod.py"
    mod.write_text("import os\n" + mod.read_text(encoding="utf-8"), encoding="utf-8")
    tools = _install_sarif_writer(tmp_path)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(tools / "sarif.sh")]))
    monkeypatch.setattr(
        "issuesmith.gates.command._baseline_ref",
        lambda _root, _base: "no-such-baseline-ref-for-test",
    )
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert "baseline unavailable" in violations[0].message


def test_sarif_unreadable_report_falls_back_to_exit_code(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 AC-5 — missing or invalid SARIF falls back to command output tail."""
    _origin, clone = sarif_repo
    marker = "sarif-report-unavailable-marker"
    broken = tmp_path / "broken-sarif.sh"
    broken.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            mkdir -p reports
            echo {marker}
            echo not-json > reports/out.sarif
            exit 2
            """
        ),
        encoding="utf-8",
    )
    broken.chmod(0o755)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, _checks_with_sarif([str(broken)]))
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert marker in violations[0].message


def test_lint_without_report_still_uses_exit_code(
    sarif_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #8435 — lint without report keeps lint.command_failure on nonzero exit."""
    _origin, clone = sarif_repo
    fail = tmp_path / "fail.sh"
    fail.write_text("#!/bin/sh\necho broken\nexit 1\n", encoding="utf-8")
    fail.chmod(0o755)
    _load_config(tmp_path, monkeypatch)
    _write_checks(clone, {"lint": {"command": [str(fail)]}})
    gate = WORKTREE_GATES["lint"](clone, [], "main")
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "lint.command_failure"
    assert "broken" in violations[0].message
