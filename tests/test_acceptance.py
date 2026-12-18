"""Data acceptance: field evidence, coverage, blocking flags and the acceptance report."""

import json
import os
from datetime import date
from pathlib import Path

import pytest

import trada_fetch
from trada.prereg import load_registration

from tests.support.fetch_env import (
    _accepted,
    _bars,
    _delivery,
    _env,
    _FakeSource,
    _fetch_env,
    _field_evidence,
    _passing_fetch_env,
    _snapshot,
    _SyntheticSource,
    REPO,
)


FIRST_SESSION = date(2007, 1, 11)


def test_shv_from_first_session_passes_check1(tmp_path, monkeypatch):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src.shv_start = FIRST_SESSION
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0


def test_shv_starting_after_first_session_fails_check1(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src.shv_start = date(2007, 1, 12)  # the first session 2007-01-11 is missing
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert "2007-01-11" in capsys.readouterr().out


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


class _NoShvSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        if symbol == self.risk_free:
            return ()
        return super().fetch_bars(symbol, start, end)


def test_missing_shv_coverage_fails_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _NoShvSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


class _ShvGapSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol == self.risk_free:
            bars = tuple(b for b in bars if b.day != date(2008, 1, 10))
        return bars


def test_interior_shv_gap_before_cutoff_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _ShvGapSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def _verify(evidence, p, research):
    from trada_fetch.field_evidence import verify_field_evidence
    return verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                                 fee_address=p.raw["fees"]["schedule"],
                                 history_start=p.history_start.isoformat(),
                                 history_end=p.history_end.isoformat(),
                                 acceptance_dir=research / "acceptance")


def test_field_evidence_refuses_a_pending_retrieval_date(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["fields"]["close"]["retrieved_on"] = "date pending"
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_field_evidence_refuses_a_quotation_absent_from_the_copy(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    import hashlib
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    copy = research / "acceptance" / evidence["fields"]["close"]["copy"]
    body = b"an unrelated document with no definition"
    copy.write_bytes(body)
    evidence["fields"]["close"]["sha256"] = hashlib.sha256(body).hexdigest()
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_field_evidence_refuses_an_undocumented_close_form(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["close_form"] = "with_extended_hours_trades"
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_malformed_field_evidence_fails_cleanly(tmp_path, monkeypatch, capsys):
    # review 3: a JSON array (not a mapping) must refuse with exit 64, not crash with 1.
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    ev = research / "field-evidence.json"
    ev.write_text(json.dumps(["not", "a", "mapping"]), encoding="utf-8")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(ev))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert "refused" in capsys.readouterr().out


def test_fee_url_is_not_field_evidence(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    for f in ev["fields"].values():
        f["address"] = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


def test_integer_coverage_end_fails_cleanly(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["range_end"] = 20261204
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)  # a field-evidence refusal, not an internal exit 1


def test_acceptance_report_carries_source_facts(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    facts = report["source_facts"]
    for key in ("V9", "V13", "V14", "V15", "V17", "V20"):
        assert key in facts
        assert facts[key]["outstanding_limits"]
        assert facts[key]["topic"]
    # The labels must carry the design B.2 meaning, not only a topic string (review 4).
    assert "capital" in facts["V14"]["topic"].lower()
    assert "payment-date" in facts["V15"]["topic"].lower() and "2005" in facts["V15"]["topic"]
    assert "volume" in facts["V17"]["topic"].lower() and "adjusted_close" in facts["V17"]["topic"]
    # V20 names declaration-date coverage of both dividends and splits back to 2005 (X3).
    assert "declaration" in facts["V20"]["topic"].lower()
    assert "dividend" in facts["V20"]["topic"].lower() and "split" in facts["V20"]["topic"].lower()
    assert "2005" in facts["V20"]["topic"]
    assert "pay date" in facts["V15"]["registered_statement"]
    assert facts["V17"]["registered_statement"] == p.raw["data"]["adjustment"]


APPROVED = "base-trend-001.toml"


@pytest.mark.parametrize("end", ["20261204", "20260101"])
def test_basic_format_coverage_end_is_refused(tmp_path, monkeypatch, end):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["range_end"] = end
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


def test_basic_format_retrieval_date_is_refused(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["fields"]["open"]["retrieved_on"] = "20261208"
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


def test_source_facts_match_design_b2(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    facts = report["source_facts"]
    assert "capital" in facts["V14"]["topic"].lower()
    assert "payment-date" in facts["V15"]["topic"].lower() and "2005" in facts["V15"]["topic"]
    assert "volume" in facts["V17"]["topic"].lower() and "adjusted_close" in facts["V17"]["topic"]
    assert "V20" in facts and "declaration" in facts["V20"]["topic"].lower()
    assert "dividend" in facts["V20"]["topic"].lower() and "split" in facts["V20"]["topic"].lower()
    assert "pay date" in facts["V15"]["registered_statement"]
    assert facts["V17"]["registered_statement"] == p.raw["data"]["adjustment"]


def test_topic_names_dividend_and_split_declaration_dates(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    import json
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    topic = report["source_facts"]["V20"]["topic"].lower()
    assert "declaration" in topic and "dividend" in topic and "split" in topic and "2005" in topic
