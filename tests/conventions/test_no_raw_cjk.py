"""Tracked files contain no raw CJK characters; tests spell them with backslash-u escapes."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x1100, 0x11FF),
    (0x2E80, 0x9FFF),
    (0xAC00, 0xD7AF),
    (0xF900, 0xFAFF),
    (0xFE30, 0xFE4F),
    (0xFF00, 0xFFEF),
    (0x20000, 0x3FFFF),
)


def is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in CJK_RANGES)


def find_raw_cjk(root: Path, paths: Iterable[str]) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in paths:
        full = root / path
        if not full.is_file():
            continue
        data = full.read_bytes()
        if b"\x00" in data:
            continue
        text = data.decode("utf-8", errors="replace")
        for number, line in enumerate(text.split("\n"), start=1):
            if any(is_cjk(ch) for ch in line):
                hits.append((path, number, ascii(line)))
    return hits


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    ).stdout
    return [p.decode("utf-8", errors="replace") for p in out.split(b"\x00") if p]


def test_tracked_files_have_no_raw_cjk() -> None:
    hits = find_raw_cjk(ROOT, tracked_files(ROOT))
    assert hits == [], "\n".join(f"{p}:{n}: {line}" for p, n, line in hits)


def test_reports_raw_cjk_character(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("y = 1\nx = '" + chr(0x65E5) + "'\n", encoding="utf-8")
    result = find_raw_cjk(tmp_path, ["a.py"])
    assert len(result) == 1
    assert result[0][0] == "a.py"
    assert result[0][1] == 2


def test_escaped_form_is_not_reported(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = '\\u65e5'\n", encoding="utf-8")
    assert find_raw_cjk(tmp_path, ["a.py"]) == []


def test_reports_every_hit_across_files(tmp_path: Path) -> None:
    ch = chr(0x65E5)
    (tmp_path / "a.py").write_text(f"a = '{ch}'\nok = 1\nb = '{ch}'\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(f"ok = 1\nc = '{ch}'\n", encoding="utf-8")
    result = find_raw_cjk(tmp_path, ["a.py", "b.py"])
    assert [(p, n) for p, n, _ in result] == [("a.py", 1), ("a.py", 3), ("b.py", 2)]


def test_skips_binary_file(tmp_path: Path) -> None:
    (tmp_path / "img.bin").write_bytes(b"\x00" + chr(0x65E5).encode("utf-8"))
    assert find_raw_cjk(tmp_path, ["img.bin"]) == []
