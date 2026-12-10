"""PR B round 2 / review 1: Q-A — a dated supply_missing_fact resolution supplies a
settlement notice date. The correction is keyed by symbol and record identity, needs a
verified issuer saved copy, and is applied by the real fetch check before acceptance
(R-3, R-4). The engine reads the corrected split from the snapshot and the stop clears.
A wrong record digest, a replacement digest mismatch, a vendor source or an author equal
to the reviewer leaves the stop in place.

Each test fails on aacaf6b: the old snapshot indexed replacements by row digest alone
(no symbol), accepted an abbreviated hash with no saved issuer document, and trusted a
self-written passing report instead of running the check.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.backtest.engine import BacktestError, RunSpec, run_backtest
from trada.config import load_limits
from trada.data.cache import event_content_digest, event_record_identity, events_to_rows
from trada.data.events import Split
from trada.prereg import load_registration
from trada.research.runner import read_snapshot
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, _field_evidence, _SyntheticSource, REPO

CAL = calendar()
EX = date(2006, 6, 1)
NOTICE = date(2006, 5, 20)


def _split():
    return Split("SPY", EX, D(1), D(4), announced_on=date(2006, 5, 1),
                 evidence_kind="date_only", cash_in_lieu=True,
                 cash_in_lieu_pay_date=date(2006, 6, 10), cash_in_lieu_amount=D(40),
                 cash_in_lieu_announced_on=None, cash_in_lieu_evidence_kind=None)


class _SettlementSource(_SyntheticSource):
    def __init__(self, prereg, split):
        super().__init__(prereg)
        self.split = split

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        bars = super().fetch_bars(symbol, start, end)
        if symbol != self.split.symbol:
            return bars
        # As-traded prices after a 1-for-4 reverse split scale by 1/factor; the vendor
        # adjusted close stays the continuous series, so the adjustment check agrees.
        inv = D(1) / self.split.factor
        out = []
        for b in bars:
            if b.day >= self.split.ex_date and b.close is not None:
                out.append(regular_bar(b.day, b.open * inv, b.high * inv, b.low * inv,
                                       b.close * inv, b.volume, b.vendor_adj_close))
            else:
                out.append(b)
        return tuple(out)

    def fetch_events(self, symbol, start, end):
        if symbol == self.split.symbol and start <= self.split.ex_date <= end:
            return (), (self.split,)
        return (), ()


def _vendor_row(split):
    return events_to_rows((), (split,), ())[0]


def _replacement_row(split):
    row = dict(_vendor_row(split))
    row["cash_in_lieu_announced_on"] = NOTICE.isoformat()
    row["cash_in_lieu_evidence_kind"] = "date_only"
    return row


def _issuer_copy(research, body=b"issuer settlement notice dated 2006-05-20"):
    sha = hashlib.sha256(body).hexdigest()
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / f"{sha}.txt").write_bytes(body)
    return sha


def _resolution_toml(vendor_row, replacement_row, *, independent_source,
                     reviewer="qa", author="irbux", record_digest=None, replacement_digest=None):
    rd = record_digest if record_digest is not None else event_record_identity("SPY", vendor_row)
    repd = replacement_digest if replacement_digest is not None else event_content_digest([replacement_row])
    lines = ['\n[[entry]]', 'kind = "supply_missing_fact"', f'record_digest = "{rd}"',
             f'independent_source = "{independent_source}"', f'reviewer = "{reviewer}"',
             f'replacement_digest = "{repd}"', f'author = "{author}"', '[entry.replacement]']
    for k, v in replacement_row.items():
        lines.append(f'{k} = "{v}"')
    return "\n".join(lines) + "\n"


def _setup(tmp_path, monkeypatch, make_toml=None):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    split = _split()
    src = _SettlementSource(p, split)
    if make_toml is not None:
        res = repo / "prereg" / "base-trend-001.resolutions.toml"
        res.write_text(res.read_text() + make_toml(research), encoding="utf-8")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src) == 0
    # The real check applies the committed correction and records the passing receipt.
    assert trada_fetch.main("check", source_obj=src) == 0
    return repo, research, p, split


def _run(research, p, vintage):
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    snap = research / "snapshots" / f"vintage-{vintage}"
    hist = read_snapshot(snap, CAL, cutoff=date(2011, 2, 1))
    start = date(2006, 2, 1)
    spec = RunSpec(start, date(2006, 7, 1), ((start, p.variant_params(1)),), (1, 0))
    return run_backtest(hist, p, limits, p.sizing, spec)


def test_qa_settlement_with_no_notice_stops(tmp_path, monkeypatch, capsys):
    repo, research, p, split = _setup(tmp_path, monkeypatch)
    assert trada_fetch.main("snapshot", source_obj=_SettlementSource(p, split)) == 0
    capsys.readouterr()
    with pytest.raises(BacktestError):
        _run(research, p, 1)


def test_qa_valid_resolution_clears_the_stop(tmp_path, monkeypatch, capsys):
    split = _split()
    vendor, replacement = _vendor_row(split), _replacement_row(split)

    def make(research):
        sha = _issuer_copy(research)
        src = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
        return _resolution_toml(vendor, replacement, independent_source=src)

    repo, research, p, split = _setup(tmp_path, monkeypatch, make)
    assert trada_fetch.main("snapshot", source_obj=_SettlementSource(p, split)) == 0
    capsys.readouterr()
    result = _run(research, p, 1)  # the corrected split posts; no stop
    assert result.final_state is not None
    manifest = json.loads((research / "snapshots" / "vintage-1" / "manifest.json").read_text())
    assert manifest["resolutions_applied"]


@pytest.mark.parametrize("bad", ["record", "replacement", "vendor", "author", "abbrev"])
def test_qa_invalid_resolution_has_no_effect(tmp_path, monkeypatch, capsys, bad):
    split = _split()
    vendor, replacement = _vendor_row(split), _replacement_row(split)

    def make(research):
        sha = _issuer_copy(research)
        good_src = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
        if bad == "record":
            return _resolution_toml(vendor, replacement, independent_source=good_src, record_digest="sha256:wrong")
        if bad == "replacement":
            return _resolution_toml(vendor, replacement, independent_source=good_src, replacement_digest="sha256:wrong")
        if bad == "vendor":
            return _resolution_toml(vendor, replacement, independent_source="vendor")
        if bad == "abbrev":
            return _resolution_toml(vendor, replacement,
                                    independent_source="https://issuer.example/doc 2026-12-08 sha256:abc")
        return _resolution_toml(vendor, replacement, independent_source=good_src,
                                reviewer="irbux", author="irbux")

    repo, research, p, split = _setup(tmp_path, monkeypatch, make)
    assert trada_fetch.main("snapshot", source_obj=_SettlementSource(p, split)) == 0
    capsys.readouterr()
    manifest = json.loads((research / "snapshots" / "vintage-1" / "manifest.json").read_text())
    assert not manifest["resolutions_applied"]  # no effect
    with pytest.raises(BacktestError):
        _run(research, p, 1)