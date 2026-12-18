"""Snapshots: the self-checking vintage, its bounds, read-only files and sealing of later rows."""

import json
import os
import subprocess
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import trada_fetch
from trada.cli import main
from trada.clock import FixedClock
from trada.data.bars import regular_bar
from trada.prereg import load_registration
from trada.research import runner
from trada.research.ledger import Ledger

from tests.support.fetch_env import (
    _commit,
    _delivery,
    _entry_block,
    _env,
    _fetch_env,
    _field_evidence,
    _passing_fetch_env,
    _SyntheticSource,
    CUTOFF,
    END,
    NOW,
    START,
)
from tests.test_research_cli import CONFIG


def test_snapshot_runs_its_own_checks_without_a_prior_check(tmp_path, monkeypatch, capsys):
    # item 4: acceptance never depends on an earlier report file.
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    assert (research / "snapshots" / "vintage-1" / "manifest.json").is_file()


def test_snapshot_binds_the_numbered_vintage_and_receipt(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    out = capsys.readouterr().out
    snap = research / "snapshots" / "vintage-1"
    assert (snap / "manifest.json").is_file()
    assert (snap / "report.json").is_file()
    assert "predecessor = 0" in out and 'scope = "train-1"' in out
    report = json.loads((snap / "report.json").read_text())
    assert report["passing"] is True and report["snapshot_digest"]
    assert report["field_evidence"]["close_form"]
    ledger = Ledger(research, FixedClock(NOW))
    accepted = [r for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert accepted and accepted[-1]["data"]["number"] == 1
    assert accepted[-1]["data"]["scope"] == "train-1"
    assert accepted[-1]["data"]["snapshot_digest"] and accepted[-1]["data"]["acceptance_report_digest"]


def test_train1_snapshot_is_physically_bounded_and_readonly(tmp_path, monkeypatch, capsys):
    import csv
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    manifest = json.loads((snap / "manifest.json").read_text())
    assert manifest["scope"] == "train-1" and manifest["cutoff_session"] == "2011-02-01"
    for path in (snap / "bars").glob("*.csv"):
        with path.open(newline="") as handle:
            assert all(row["date"] <= "2011-02-01" for row in csv.DictReader(handle))
    assert all((f.stat().st_mode & 0o222) == 0 for f in snap.rglob("*") if f.is_file())


class _CutoffAdjSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        out = []
        for b in bars:
            if b.day == date(2011, 2, 1) and b.vendor_adj_close is not None:
                out.append(regular_bar(b.day, b.open, b.high, b.low, b.close, b.volume,
                                       b.vendor_adj_close * D("1.01")))
            else:
                out.append(b)
        return tuple(out)


def test_cutoff_adjustment_change_fails_the_bounded_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _CutoffAdjSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_staged_snapshot_refuses_an_orphan_directory(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    orphan = research / "snapshots" / "vintage-1"
    orphan.mkdir(parents=True)
    f = orphan / "partial.txt"
    f.write_text("interrupted")
    f.chmod(0o444)
    before_stat = f.lstat()
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    out = capsys.readouterr().out
    assert "docs/price-cache.md" in out
    assert "--recover-unfinished" not in out
    assert "1" not in out
    assert f.read_text() == "interrupted"
    after_stat = f.lstat()
    assert after_stat.st_ino == before_stat.st_ino
    assert after_stat.st_mode == before_stat.st_mode
    assert not (orphan / "manifest.json").exists()
    accepted = [r for r in Ledger(research, FixedClock(NOW)).records() if r["type"] == "vintage_accepted"]
    assert accepted == []


def test_later_file_damage_does_not_change_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    assert trada_fetch.main("bars", source_obj=src, start=START, end=END) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    late = next((cache / "v1" / "eodhd" / "generations" / "g1" / "later").glob("SPY.json"))
    with late.open("ab") as f:
        f.write(b" ")
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_old_format_later_termination_is_unread(tmp_path, monkeypatch, capsys):
    from trada.data.cache import GenerationMeta, write_generation
    from trada.data.events import Termination
    repo, research, p = _env(tmp_path, monkeypatch)
    cal = runner.load_default_calendar()
    src = _SyntheticSource(p)
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    dates = cal.sessions_between(p.history_start, date(2011, 2, 4))
    bars = {s: src.fetch_bars(s, p.history_start, dates[-1]) for s in (*p.symbols, p.risk_free_proxy)}
    meta = GenerationMeta(p.data_source, p.data_plan, "2026-12-08", "2026-12-10T18:00:00Z",
                          CUTOFF.isoformat(), cal.name, cal.version, cal.sha256)
    for n, terms in [(1, {}), (2, {"SPY": Termination("SPY", date(2011, 2, 4), D(25))})]:
        write_generation(cache, f"g{n}", meta, bars=bars, terminations=terms)
        for cmd in ("check", "snapshot"):
            code = main(["fetch", cmd])
            cap = capsys.readouterr()
            assert code == 0, (n, cmd, code, cap.out, cap.err)
            assert "2011-02-04" not in cap.out  # the withheld date is never printed


def test_legacy_mixed_generation_is_refused(tmp_path, monkeypatch, capsys):
    from trada.data.cache import (GenerationMeta, write_generation, bar_content_digest,
                                  _parse_csv_bytes, BAR_COLUMNS, generation_digest)
    from trada.canonical import sha256_hex
    repo, research, p = _env(tmp_path, monkeypatch)
    cal = runner.load_default_calendar()
    src = _SyntheticSource(p)
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    # The old writer used the requested delivery end as the cutoff and mixed later rows
    # into the market files. A later row carries an invalid class.
    end = date(2011, 2, 4)
    bars = {s: src.fetch_bars(s, p.history_start, end) for s in (*p.symbols, p.risk_free_proxy)}
    meta = GenerationMeta(p.data_source, p.data_plan, "2026-12-08", "2026-12-10T18:00:00Z",
                          end.isoformat(), cal.name, cal.version, cal.sha256)
    write_generation(cache, "g1", meta, bars=bars)
    gen = cache / "v1" / "eodhd" / "generations" / "g1"
    spy = gen / "bars" / "SPY.csv"
    lines = spy.read_text().splitlines()
    last = lines[-1].split(",")
    last[1] = "broken"  # a Bar object cannot hold an invalid class; write it raw
    lines[-1] = ",".join(last)
    raw = ("\n".join(lines) + "\n").encode()
    spy.write_bytes(raw)
    manifest = json.loads((gen / "manifest.json").read_text())
    rows = _parse_csv_bytes(raw, BAR_COLUMNS, "SPY bars")
    for e in manifest["files"]:
        if e["symbol"] == "SPY" and e["kind"] == "bars":
            e["sha256"] = sha256_hex(raw)
            e["content_digest"] = bar_content_digest(rows)
    manifest["generation_digest"] = generation_digest(manifest)
    (gen / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1))
    for cmd in ("check", "snapshot"):
        code = main(["fetch", cmd])
        cap = capsys.readouterr()
        assert code == 64, (cmd, code, cap.out, cap.err)
        assert "legacy mixed" in cap.out
        assert "broken" not in cap.out and "2011-02-04" not in cap.out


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


def test_train1_snapshot_is_bounded(tmp_path, monkeypatch, capsys):
    import csv
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    for path in (snap / "bars").glob("*.csv"):
        with path.open(newline="") as handle:
            assert all(row["date"] <= "2011-02-01" for row in csv.DictReader(handle))
