"""PR B round 2: Q-A — a dated supply_missing_fact resolution supplies a settlement
notice date. The correction is applied only when a vintage is accepted (fetch snapshot);
the engine reads the corrected split from the guard's History and the stop no longer
fires. A wrong record digest, a replacement digest mismatch, a vendor source or an
author equal to the reviewer leaves the stop in place.

Each test fails on the restored step-5 code (93c79c5), which never applied a resolution
to the accepted snapshot.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.backtest.engine import BacktestError, RunSpec, run_backtest
from trada.canonical import hash_canonical
from trada.config import load_limits
from trada.data.cache import (PinnedReader, read_current, event_content_digest, events_to_rows)
from trada.data.events import Split
from trada.prereg import load_registration
from trada.research.runner import read_snapshot
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, _SyntheticSource, REPO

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


def _resolution_toml(vendor_row, replacement_row, *, independent_source=None,
                     reviewer="qa", author="irbux", record_digest=None, replacement_digest=None):
    rd = record_digest if record_digest is not None else event_content_digest([vendor_row])
    repd = replacement_digest if replacement_digest is not None else event_content_digest([replacement_row])
    src = independent_source if independent_source is not None else "https://issuer.example/doc 2026-12-08 sha256:abc"
    lines = ['\n[[entry]]', 'kind = "supply_missing_fact"', f'record_digest = "{rd}"',
             f'independent_source = "{src}"', f'reviewer = "{reviewer}"',
             f'replacement_digest = "{repd}"', f'author = "{author}"', '[entry.replacement]']
    for k, v in replacement_row.items():
        lines.append(f'{k} = "{v}"')
    return "\n".join(lines) + "\n"


def _setup(tmp_path, monkeypatch, resolution_toml=None):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    split = _split()
    src = _SettlementSource(p, split)
    assert trada_fetch.main("bars", source_obj=src) == 0
    # Bind a passing acceptance report to the generation digest (the acceptance blocking
    # is tested separately; here we focus on the resolution application).
    import os
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    gen_id = read_current(cache, "eodhd")
    reader = PinnedReader(cache, "eodhd", gen_id)
    report = {"schema": "trada/acceptance/1", "field_definitions_ok": True, "visible_issues": [],
              "visible_count": 0, "later_sessions": "sealed", "sealed_digest": hash_canonical([]),
              "generation_id": gen_id, "generation_digest": reader.manifest["generation_digest"],
              "passing": True}
    acc = research / "acceptance" / "current"
    acc.mkdir(parents=True, exist_ok=True)
    from trada.canonical import canonical_dumps
    (acc / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
    if resolution_toml is not None:
        res = repo / "prereg" / "base-trend-001.resolutions.toml"
        res.write_text(res.read_text() + resolution_toml, encoding="utf-8")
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
    toml = _resolution_toml(_vendor_row(split), _replacement_row(split))
    repo, research, p, split = _setup(tmp_path, monkeypatch, toml)
    assert trada_fetch.main("snapshot", source_obj=_SettlementSource(p, split)) == 0
    capsys.readouterr()
    result = _run(research, p, 1)  # the corrected split posts; no stop
    assert result.final_state is not None
    # The correction is recorded as applied in the snapshot manifest.
    import json
    manifest = json.loads((research / "snapshots" / "vintage-1" / "manifest.json").read_text())
    assert manifest["resolutions_applied"]


@pytest.mark.parametrize("bad", ["record", "replacement", "vendor", "author"])
def test_qa_invalid_resolution_has_no_effect(tmp_path, monkeypatch, capsys, bad):
    split = _split()
    vendor, replacement = _vendor_row(split), _replacement_row(split)
    if bad == "record":
        toml = _resolution_toml(vendor, replacement, record_digest="sha256:wrong")
    elif bad == "replacement":
        toml = _resolution_toml(vendor, replacement, replacement_digest="sha256:wrong")
    elif bad == "vendor":
        toml = _resolution_toml(vendor, replacement, independent_source="vendor")
    else:
        toml = _resolution_toml(vendor, replacement, reviewer="irbux", author="irbux")
    repo, research, p, split = _setup(tmp_path, monkeypatch, toml)
    assert trada_fetch.main("snapshot", source_obj=_SettlementSource(p, split)) == 0
    capsys.readouterr()
    import json
    manifest = json.loads((research / "snapshots" / "vintage-1" / "manifest.json").read_text())
    assert not manifest["resolutions_applied"]  # no effect
    with pytest.raises(BacktestError):
        _run(research, p, 1)