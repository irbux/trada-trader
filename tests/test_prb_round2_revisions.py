"""PR B round 2: historical revision checks (re-review finding 15 / SME 7).

Each test fails on the restored step-5 code (93c79c5) and passes after the fix.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from trada.clock import FixedClock
from trada.data.bars import regular_bar
from trada.data.events import Dividend
from trada.research.ledger import Ledger
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, NOW
import trada_fetch

CAL = calendar()
START, END = date(2005, 1, 3), date(2005, 1, 10)


class _VarSource:
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, symbols, volume=D(1000), divs=(), drop_day=None):
        self.symbols = symbols
        self.volume = volume
        self.divs = divs
        self.drop_day = drop_day

    def fetch_bars(self, symbol, start, end):
        return tuple(regular_bar(d, D(100), D(101), D(99), D(100), self.volume, D(100))
                     for d in CAL.sessions_between(start, end) if d != self.drop_day)

    def fetch_events(self, symbol, start, end):
        return self.divs, ()


def _fetch_records(research):
    return [r for r in Ledger(research, FixedClock(NOW)).records() if r["type"] == "fetch"]


def test_f15_restated_volume_is_not_a_content_revision(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"], volume=D(1000)),
                            start=START, end=END) == 0
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"], volume=D(2000)),
                            start=START, end=END) == 0
    capsys.readouterr()
    second = _fetch_records(research)[-1]
    assert second["data"]["visible_differences"] == []


def test_f15_removed_row_is_detected(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"]), start=START, end=END) == 0
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"], drop_day=date(2005, 1, 5)),
                            start=START, end=END) == 0
    capsys.readouterr()
    diffs = _fetch_records(research)[-1]["data"]["visible_differences"]
    assert any(d["date"] == "2005-01-05" and d["change"] == "removed" for d in diffs)


def test_f15_event_revision_is_detected(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    div1 = (Dividend("SPY", date(2005, 1, 5), D(1), pay_date=date(2005, 1, 10),
                     announced_on=date(2005, 1, 3), evidence_kind="date_only"),)
    div2 = (Dividend("SPY", date(2005, 1, 5), D(2), pay_date=date(2005, 1, 10),
                     announced_on=date(2005, 1, 3), evidence_kind="date_only"),)
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"], divs=div1), start=START, end=END) == 0
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"], divs=div2), start=START, end=END) == 0
    capsys.readouterr()
    diffs = _fetch_records(research)[-1]["data"]["visible_differences"]
    assert any(d["date"] == "2005-01-05" and d.get("kind") == "dividend" for d in diffs)


def test_f15_uniform_sealed_receipt_even_with_no_later_revision(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=_VarSource(["SPY"]), start=START, end=END) == 0
    out = capsys.readouterr().out
    types = [r["type"] for r in Ledger(research, FixedClock(NOW)).records()]
    assert "sealed_detail" in types  # the same receipt form even when nothing is sealed
    assert list((research / "sealed").iterdir())
    assert "later sessions: sealed sha256:" in out