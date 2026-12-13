"""scope_coupling: deletion-key stem boundaries for deletion reference checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith.gate_rules import scope_coupling
from tests.gate_rules import test_scope_coupling as _base
from tests.gate_rules.test_scope_coupling import _body, _init_repo

_clear_config_cache = _base._clear_config_cache


def test_memory_dream_stem_boundary(tmp_path):
    root = tmp_path / "dream_py"
    files = {
        "scripts/memory-dream.py": "# module\n",
        "tools/fail.py": '"memory_dream_2026-09-27.failed"\n',
        "tools/import.py": "import memory_dream\n",
    }
    _init_repo(root, files)
    body = _body(
        ["scripts/memory-dream.py"],
        rows="| sumipan/issuesmith | scripts/memory-dream.py | delete | retire |",
    )
    refs = scope_coupling.uncovered_deletion_references(
        body, ["scripts/memory-dream.py"], root
    )
    referrers = refs.get("scripts/memory-dream.py", [])
    assert "tools/fail.py" not in referrers
    assert "tools/import.py" not in referrers


@pytest.fixture()
def post_repo(tmp_path: Path) -> Path:
    root = tmp_path / "post_repo"
    files = {
        "skills/a/scripts/post.py": "# deleted target\n",
        "skills/a/scripts/runner.py": "import post\n",
        "skills/a/scripts/relative.py": "from . import post\n",
        "tools/import_pkg.py": "from skills.a.scripts import post\n",
        "tools/import_other.py": "from tools.slack.batch_notify import post\n",
        "tools/import_cross.py": "import post\n",
        "tools/dynamic.py": (
            'loader = spec_from_file_location("post", root / "post.py")\n'
        ),
        "tools/false_app.py": '@app.post("/sessions", response_model=SessionOut)\n',
        "tools/false_help.py": 'help="Do not post to Slack"\n',
        "tools/false_doc.py": '"""Load and post results."""\n',
    }
    return _init_repo(root, files)


def test_stem_post_true_positives_included(post_repo):
    body = _body(
        ["skills/a/scripts/post.py"],
        rows="| sumipan/issuesmith | skills/a/scripts/post.py | delete | retire |",
    )
    refs = scope_coupling.uncovered_deletion_references(
        body, ["skills/a/scripts/post.py"], post_repo
    )
    referrers = refs.get("skills/a/scripts/post.py", [])
    for path in (
        "skills/a/scripts/runner.py",
        "skills/a/scripts/relative.py",
        "tools/import_pkg.py",
        "tools/dynamic.py",
    ):
        assert path in referrers
