"""PR B: acceptance field evidence, blocking, and the self-checking snapshot (addendum
items 4, 6, 8). fetch check is a preview; fetch snapshot runs every check on exactly the
bounded train-1 rows in the same process and writes only when every check passes.
"""

from __future__ import annotations

import json
from datetime import date

import trada_fetch
from trada.clock import FixedClock
from trada.research.ledger import Ledger
from tests.support.backtest import calendar
from tests.test_review_round5_research import (
    _passing_fetch_env, _field_evidence, _fetch_env, _FakeSource, NOW)

CAL = calendar()


def test_fee_document_as_field_evidence_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, fee=True)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_missing_field_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, drop="close")
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_coverage_starting_after_the_registered_start_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, range_start="2005-02-01")
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_short_undocumented_delivery_fails(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    from trada.prereg import load_registration
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    src = _FakeSource(["SPY"])
    assert trada_fetch.main("bars", source_obj=src, start=date(2005, 1, 3), end=date(2005, 1, 10)) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_unresolved_visible_flag_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2006, 1, 10))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_later_issue_does_not_block_train1(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    out = capsys.readouterr().out
    assert "2011-03-01" not in out  # later detail is never printed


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