"""No host path of the agent-hub machine in the source or the tests."""

from __future__ import annotations

from pathlib import Path

import trada

REPO_ROOT = Path(__file__).resolve().parent.parent
# Built from 2 parts, so this file does not contain the text itself.
NEEDLE = "/srv" + "/agent-hub"


def _scan(folder: Path) -> list[str]:
    found = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            if NEEDLE in path.read_text(errors="replace"):
                found.append(str(path.relative_to(folder)))
    return found


def test_no_host_path_in_the_package():
    assert _scan(Path(trada.__file__).resolve().parent) == []


def test_no_host_path_in_the_tests():
    assert _scan(REPO_ROOT / "tests") == []


def test_no_host_path_in_src_when_present():
    src = REPO_ROOT / "src"
    if src.is_dir():  # the image has no src folder; the package scan covers it there
        assert _scan(src) == []
