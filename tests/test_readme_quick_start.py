import os
import subprocess
import sys
from pathlib import Path

from issuesmith import env as issuesmith_env


def _quick_start_commands(readme: str) -> list[str]:
    lines = readme.splitlines()
    assert "## Quick Start" in lines, "README.md has no '## Quick Start' section"
    rest = lines[lines.index("## Quick Start") + 1 :]
    section = []
    for line in rest:
        if line.startswith("## "):
            break
        section.append(line)
    block: list[str] = []
    state = "before"
    for line in section:
        if state == "before" and line.strip() == "```bash":
            state = "in"
        elif state == "in":
            if line.strip() == "```":
                state = "done"
                break
            block.append(line)
    assert state == "done", "Quick Start has no closed bash block"
    commands = [x for x in block if x.strip() and not x.lstrip().startswith("#")]
    assert commands, "the first bash block of Quick Start has no command lines"
    return commands


def test_quick_start_commands_run_with_local_forge(pytestconfig, tmp_path):
    root: Path = pytestconfig.rootpath
    commands = _quick_start_commands((root / "README.md").read_text(encoding="utf-8"))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("python", "python3"):
        (bin_dir / name).symlink_to(sys.executable)
    work = tmp_path / "work"
    work.mkdir()

    env = dict(os.environ)
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GHDAG_FORGE",
        "GHDAG_FORGE_ROOT",
        issuesmith_env.CONFIG,
    ):
        env.pop(name, None)
    assert not any("GHDAG_" in c for c in commands)
    src = str(root / "src")
    old_pp = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src + (os.pathsep + old_pp if old_pp else "")
    env["PATH"] = os.pathsep.join(
        [str(bin_dir), str(Path(sys.executable).parent), env.get("PATH", "")]
    )

    for line in commands:
        proc = subprocess.run(
            ["bash", "-c", line],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, (
            f"command failed ({proc.returncode}): {line}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
