"""PR B round 2: acceptance field evidence, blocking, the owner-acceptance handoff and
the physically bounded train-1 snapshot (re-review findings 2, 3, 5; SME 2, 6, 7).

Each test fails on the restored step-5 code (93c79c5): the old check used the fee
schedule as field evidence, took coverage from observed rows, returned success with
visible issues, and the old snapshot copied the full generation to a generation-id path
without an acceptance receipt or a numbered vintage.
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


def test_f2_fee_document_as_field_evidence_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, fee=True)  # the fee schedule is not price evidence
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert not (research / "acceptance" / "current" / "report.json").exists()


def test_f2_missing_field_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, drop="close")
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_f2_coverage_starting_after_the_registered_start_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    _field_evidence(research, p, range_start="2005-02-01")  # short of 2005-01-03
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_f2_short_undocumented_delivery_fails(tmp_path, monkeypatch, capsys):
    # A two-session single-instrument delivery is short of the registered span/universe.
    repo, research = _fetch_env(tmp_path, monkeypatch)
    from trada.prereg import load_registration
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    src = _FakeSource(["SPY"])
    assert trada_fetch.main("bars", source_obj=src, start=date(2005, 1, 3), end=date(2005, 1, 10)) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_f2_unresolved_visible_flag_fails(tmp_path, monkeypatch, capsys):
    # A return flag inside the train-1 range with no resolution blocks the acceptance.
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2006, 1, 10))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert not (research / "acceptance" / "current" / "report.json").exists()


def test_f2_later_issue_is_sealed_and_does_not_block_train1(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    out = capsys.readouterr().out
    report = json.loads((research / "acceptance" / "current" / "report.json").read_text())
    assert report["passing"] is True
    assert all(i["day"] is None or i["day"] <= "2011-02-01" for i in report["visible_issues"])
    assert "2011-03-01" not in out  # later detail is not printed


def test_f3_snapshot_refuses_without_a_passing_report(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    # No fetch check: the owner acceptance refuses (finding 3).
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots").exists() or not list((research / "snapshots").iterdir())


def test_f3_snapshot_binds_the_numbered_vintage_and_receipt(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    out = capsys.readouterr().out
    assert (research / "snapshots" / "vintage-1" / "manifest.json").is_file()
    assert (research / "acceptance" / "vintage-1" / "report.json").is_file()
    assert "predecessor = 0" in out and 'scope = "train-1"' in out
    ledger = Ledger(research, FixedClock(NOW))
    accepted = [r for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert accepted and accepted[-1]["data"]["number"] == 1
    assert accepted[-1]["data"]["scope"] == "train-1"
    assert accepted[-1]["data"]["snapshot_digest"] and accepted[-1]["data"]["acceptance_report_digest"]


def test_f5_train1_snapshot_is_physically_bounded(tmp_path, monkeypatch, capsys):
    # The generation holds later rows; the accepted train-1 snapshot must not (finding 5).
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    manifest = json.loads((snap / "manifest.json").read_text())
    assert manifest["scope"] == "train-1" and manifest["cutoff_session"] == "2011-02-01"
    import csv
    for path in (snap / "bars").glob("*.csv"):
        with path.open(newline="") as handle:
            assert all(row["date"] <= "2011-02-01" for row in csv.DictReader(handle))
    # The snapshot files are read-only.
    assert all((p.stat().st_mode & 0o222) == 0 for p in snap.rglob("*") if p.is_file())