"""Static look-ahead guarantees (design D.8, D.9; tests T3, T89)."""

from __future__ import annotations

import ast
from pathlib import Path

import trada
import trada.strategy

PKG = Path(trada.__file__).resolve().parent
STRATEGY = Path(trada.strategy.__file__).resolve().parent


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_d9_strategy_imports_no_cache_engine_guard_fetch():
    banned = {"trada.data.cache", "trada.backtest.engine", "trada.research.guard", "trada_fetch"}
    for path in sorted(STRATEGY.rglob("*.py")):
        names = _imports(path)
        assert not (names & banned), f"{path.name} imports {names & banned}"


def test_d8_strategy_imports_no_quality_or_resolutions():
    for path in sorted(STRATEGY.rglob("*.py")):
        names = _imports(path)
        assert "trada.data.quality" not in names
        assert not any(n.endswith("resolutions") for n in names)


def test_d8_sizing_and_selection_import_no_quality():
    for name in ("sizing.py", "research/selection.py"):
        path = PKG / name
        if path.exists():
            names = _imports(path)
            assert "trada.data.quality" not in names, name


def test_d9_planted_import_is_found(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import trada.data.cache\nimport trada_fetch\n")
    names = _imports(bad)
    assert "trada.data.cache" in names and "trada_fetch" in names


def test_t89_bar_has_date_and_no_time():
    from trada.data.bars import Bar
    fields = set(Bar.__dataclass_fields__)
    assert "day" in fields
    assert not any("time" in f or f.endswith("_at") for f in fields)