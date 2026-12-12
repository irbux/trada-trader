"""PR B item 15: sealing and causality. With identical training inputs, changing any row
after 2011-02-01 (including a malformed row) leaves the training acceptance decision, the
visible diagnostics, the submitted orders (filled and unfilled), the scores and the winner
unchanged. Later rows stay in the cache unread; nothing after the cutoff is checked, stored
in a report or printed.

Uses the real EODHD adapter with a fake transport so the later-row routing is exercised.
The training fixture is a deterministic upward trend with a no-trade session, so every
variant submits observed orders (review 14 / SME 13). The test compares the order lists
(symbol, side, quantity, session) for filled and unfilled submissions, not just aggregates.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from trada.cli import main
from trada.prereg import load_registration
from trada.research import runner
from trada_fetch.source import EodhdSource, FakeOpener
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, _field_evidence
from tests.test_research_cli import CONFIG

CAL = calendar()
START = date(2005, 1, 3)
END = date(2011, 12, 31)  # a short later period keeps the delivery small
CUTOFF = date(2011, 2, 1)
NO_TRADE = date(2006, 2, 1)  # the first scoring session: a no-trade bar gives unfilled orders


def _delivery(p, *, mutate_later=None):
    """A fake EODHD delivery for every registered series over START..END. A small
    deterministic upward trend produces observed submissions; SHV is requested from its
    own start. ``mutate_later`` rewrites a later raw row if given."""
    symbols = list(p.symbols) + [p.risk_free_proxy]
    responses = {}
    for offset, symbol in enumerate(symbols):
        request_start = date(2007, 1, 5) if symbol == p.risk_free_proxy else START
        # SHV's first trading session is 2007-01-11 (item 16); the vendor delivers no bar
        # before it, though the fetch requests from the inception 2007-01-05.
        delivery_start = date(2007, 1, 11) if symbol == p.risk_free_proxy else START
        days = CAL.sessions_between(delivery_start, END)
        rows = []
        for t, day in enumerate(days):
            price = D(100) + D("0.01") * t + D(offset) * D("0.001")
            row = {"date": day.isoformat(), "open": str(price), "high": str(price + 1),
                   "low": str(price - 1), "close": str(price), "volume": "1000",
                   "adjusted_close": str(price)}
            if day == NO_TRADE:
                row.update({n: None for n in ("open", "high", "low", "close")})
                row["volume"] = "0"
            if mutate_later is not None and day > CUTOFF:
                row = mutate_later(row, day)
                if row is None:
                    continue
            rows.append(row)
        base = "https://eodhd.com/api"
        responses[f"{base}/eod/{symbol}?from={request_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(rows).encode()
        responses[f"{base}/div/{symbol}?from={request_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
        responses[f"{base}/splits/{symbol}?from={request_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
    return EodhdSource(FakeOpener(responses))


def _commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True)


def _entry_block(out: str) -> str:
    block = out[out.index("[[entry]]"):]
    return (block.replace('accepted_by = "<owner>"', 'accepted_by = "irbux"')
            .replace('accepted_on = "<YYYY-MM-DD>"', 'accepted_on = "2026-12-09"')
            .replace('reason = "<owner reason>"', 'reason = "owner acceptance"'))


def _orders(book):
    """The submitted orders of one variant: filled and unfilled, by session, symbol,
    side and quantity (review 14 / SME 13)."""
    filled = [(str(t.day), t.symbol, t.side, str(t.qty)) for t in book.trades]
    unfilled = [(r["day"], r["symbol"], r["side"], str(r["qty"])) for r in book.unfilled_orders]
    return filled, unfilled


def _handoff(tmp_path, monkeypatch, capsys, src, *, damage_later=None):
    import trada_fetch
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src, start=START, end=END) == 0
    if damage_later is not None:
        damage_later(Path(os.environ["TRADA_CACHE_DIR"]))
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    out = capsys.readouterr().out
    header = 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
    (repo / "prereg" / "base-trend-001.vintages.toml").write_text(header + _entry_block(out))
    _commit(repo, "vintage 1")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    snap_manifest = json.loads((research / "snapshots" / "vintage-1" / "manifest.json").read_text())
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    books = []
    true_run = runner.run_backtest

    def observe(*a, **kw):
        result = true_run(*a, **kw)
        books.append(result)
        return result

    with patch.object(runner, "run_backtest", side_effect=observe):
        code = main(["--config", str(CONFIG), "backtest",
                     "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                     "--window", "train-1", "--variant", "all", "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    doc = json.loads(captured.out)
    # The training file bytes (not the retrieval timestamp) bind the training input.
    file_digests = sorted((f["symbol"], f["kind"], f["sha256"]) for f in snap_manifest["files"])
    orders = [_orders(b) for b in books]
    return file_digests, report["visible_issues"], orders, doc["selection"]


def test_later_row_change_leaves_training_unchanged(tmp_path, monkeypatch, capsys):
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    dig1, issues1, orders1, sel1 = _handoff(tmp_path / "base", monkeypatch, capsys, _delivery(p))
    # The fixture must submit observed orders, otherwise the comparison is vacuous.
    assert sum(len(f) + len(u) for f, u in orders1) > 0

    # Change a later row to a different price; the training rows are identical.
    def changed(row, day):
        if day == date(2011, 3, 1):
            row = {**row, "close": "99999", "open": "99999"}
        return row

    dig2, issues2, orders2, sel2 = _handoff(tmp_path / "changed", monkeypatch, capsys,
                                            _delivery(p, mutate_later=changed))
    assert dig1 == dig2          # the training snapshot bytes are identical
    assert issues1 == issues2    # the visible diagnostics are identical
    assert orders1 == orders2    # the filled and unfilled orders are identical
    assert sel1 == sel2          # the scores and winner are identical


def test_malformed_later_row_leaves_training_unchanged(tmp_path, monkeypatch, capsys):
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    dig1, issues1, orders1, sel1 = _handoff(tmp_path / "base", monkeypatch, capsys, _delivery(p))
    assert sum(len(f) + len(u) for f, u in orders1) > 0

    # Break a later row completely: no price, no volume. It stays unread (item 15).
    def broken(row, day):
        if day == date(2011, 3, 1):
            return {"date": day.isoformat(), "open": "", "high": "", "low": "", "close": "", "volume": ""}
        return row

    dig2, issues2, orders2, sel2 = _handoff(tmp_path / "broken", monkeypatch, capsys,
                                            _delivery(p, mutate_later=broken))
    assert dig1 == dig2
    assert issues1 == issues2
    assert orders1 == orders2
    assert sel1 == sel2


def test_unreadable_later_file_leaves_training_unchanged(tmp_path, monkeypatch, capsys):
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    dig1, issues1, orders1, sel1 = _handoff(tmp_path / "base", monkeypatch, capsys, _delivery(p))
    assert sum(len(f) + len(u) for f, u in orders1) > 0

    # Damage the stored later file after the fetch: the training reader must never open
    # or hash it, so acceptance and every submitted order stay identical (review 14).
    def damage(cache):
        late = next((cache / "v1" / "eodhd" / "generations" / "g1" / "later").glob("SPY.json"))
        with late.open("ab") as f:
            f.write(b" ")

    dig2, issues2, orders2, sel2 = _handoff(tmp_path / "damaged", monkeypatch, capsys,
                                            _delivery(p), damage_later=damage)
    assert dig1 == dig2
    assert issues1 == issues2
    assert orders1 == orders2
    assert sel1 == sel2