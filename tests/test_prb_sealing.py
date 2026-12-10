"""PR B item 15: sealing and causality. With identical training inputs, changing any row
after 2011-02-01 (including a malformed row) leaves the training acceptance decision, the
visible diagnostics, the orders, the scores and the winner unchanged. Later rows stay in
the cache unread; nothing after the cutoff is checked, stored in a report or printed.

Uses the real EODHD adapter with a fake transport so the later-row routing is exercised.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from trada.cli import main
from trada.prereg import load_registration
from trada_fetch.source import EodhdSource, FakeOpener
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, _field_evidence
from tests.test_research_cli import CONFIG

CAL = calendar()
START = date(2005, 1, 3)
END = date(2011, 12, 31)  # a short later period keeps the delivery small
CUTOFF = date(2011, 2, 1)


def _price(t: int, offset: int) -> D:
    # A small deterministic sawtooth: daily moves well under the return flag and no long
    # run of equal closes, so the training delivery passes the quality checks.
    return D(100) + D(t % 7) * D("0.5") + D(offset) * D("0.01")


def _delivery(p, *, mutate_later=None):
    """Build a fake EODHD delivery for every registered series over START..END. SHV is
    requested from its own start. ``mutate_later`` rewrites a later raw row if given."""
    from trada.data.quality import SHV_INCEPTION
    symbols = list(p.symbols) + [p.risk_free_proxy]
    responses = {}
    for offset, symbol in enumerate(symbols):
        sym_start = SHV_INCEPTION if symbol == p.risk_free_proxy else START
        days = CAL.sessions_between(sym_start, END)
        rows = []
        for t, day in enumerate(days):
            price = _price(t, offset)
            row = {"date": day.isoformat(), "open": str(price), "high": str(price + 1),
                   "low": str(price - 1), "close": str(price), "volume": "1000",
                   "adjusted_close": str(price)}
            if mutate_later is not None and day > CUTOFF:
                row = mutate_later(row, day)
                if row is None:
                    continue
            rows.append(row)
        base = f"https://eodhd.com/api"
        responses[f"{base}/eod/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(rows).encode()
        responses[f"{base}/div/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
        responses[f"{base}/splits/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
    return EodhdSource(FakeOpener(responses))


def _commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True)


def _entry_block(out: str) -> str:
    block = out[out.index("[[entry]]"):]
    return (block.replace('accepted_by = "<owner>"', 'accepted_by = "irbux"')
            .replace('accepted_on = "<YYYY-MM-DD>"', 'accepted_on = "2026-12-09"')
            .replace('reason = "<owner reason>"', 'reason = "owner acceptance"'))


def _handoff(tmp_path, monkeypatch, capsys, src):
    import trada_fetch
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src, start=START, end=END) == 0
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
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all", "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    doc = json.loads(captured.out)
    # The training file bytes (not the retrieval timestamp) bind the training input.
    file_digests = sorted((f["symbol"], f["kind"], f["sha256"]) for f in snap_manifest["files"])
    return file_digests, report["visible_issues"], doc


def _core(doc):
    """The training outcome: selection and each variant's report, without the identity,
    vintage number or ledger receipt (which name the run, not the training result)."""
    results = []
    for r in doc["results"]:
        results.append({k: v for k, v in r.items()
                        if k not in ("identity", "vintage", "snapshot_digest", "retrieval_time", "ledger")})
    return {"selection": doc["selection"], "results": results}


def test_later_row_change_leaves_training_unchanged(tmp_path, monkeypatch, capsys):
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    base_src = _delivery(p)
    dig1, issues1, doc1 = _handoff(tmp_path / "base", monkeypatch, capsys, base_src)

    # Change a later row to a different price; the training rows are identical.
    def changed(row, day):
        if day == date(2011, 3, 1):
            row = {**row, "close": "99999", "open": "99999"}
        return row

    dig2, issues2, doc2 = _handoff(tmp_path / "changed", monkeypatch, capsys, _delivery(p, mutate_later=changed))
    assert dig1 == dig2                 # the training snapshot bytes are identical
    assert issues1 == issues2           # the visible diagnostics are identical
    assert _core(doc1) == _core(doc2)   # the orders, scores and winner are identical


def test_malformed_later_row_leaves_training_unchanged(tmp_path, monkeypatch, capsys):
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    dig1, issues1, doc1 = _handoff(tmp_path / "base", monkeypatch, capsys, _delivery(p))

    # Break a later row completely: no price, no volume. It stays unread (item 15).
    def broken(row, day):
        if day == date(2011, 3, 1):
            return {"date": day.isoformat(), "open": "", "high": "", "low": "", "close": "", "volume": ""}
        return row

    dig2, issues2, doc2 = _handoff(tmp_path / "broken", monkeypatch, capsys, _delivery(p, mutate_later=broken))
    assert dig1 == dig2
    assert issues1 == issues2
    assert _core(doc1) == _core(doc2)