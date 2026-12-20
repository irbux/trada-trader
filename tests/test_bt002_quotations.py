"""Private quotation files, check-12 confirmations and schema-8 corrections.

Draft 3.4 tests 17 to 21, 31 to 36 and 40; criteria 1 to 6, 12 to 15 and 17; moved item a
(field binding by the recorded header). The cases use SPY, not EEM, so the EEM control
cannot hide a field error (criterion 5). The tests fail on 2dd7f54, except the static check
of the frozen resolutions file, which passes on both heads by design.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.canonical import sha256_hex
from trada.config import load_limits, SizingConfig
from trada.data.bars import Bar
from trada.prereg import (
    check_registration_names,
    load_approval,
    load_registration,
    load_resolutions,
    PreregError,
    REGISTRATION_SCHEMA_8,
    registration_paths,
)
from trada.research.guard import check_fetch_authorization

from tests.support.bt002 import (
    accept,
    bar_digest,
    capture,
    commit,
    confirm,
    correct,
    guard,
    passing_env,
    PKG,
    PREREG,
    REPO,
    write_evidence,
    write_kibot,
)


DAY = date(2006, 7, 12)


SYM = "SPY"


def _gap_env(tmp_path, monkeypatch, *, open_factor=D("1"), close_factor=D("0.95"), symbol=SYM, day=DAY,
             source_changes=None):
    """A delivered SPY bar whose Kibot open and close differ by the given factors."""
    env = passing_env(tmp_path, monkeypatch, fetch=False, source_kwargs={"changes": source_changes or {}})
    bar = env.src.fetch_bars(symbol, day, day)[0]
    second = write_kibot(env.research, env.src, env.p,
                         changes={symbol: {day: ((bar.open * open_factor).quantize(D("0.01")),
                                                 (bar.close * close_factor).quantize(D("0.01")))}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    return env


def _refused(env, text):
    rc, out, _ = env.check()
    assert rc == 64, out
    assert text in out, out
    if "approved input" not in out:
        assert "check 12" in out  # the finding stays blocking
    return out


def test_19_a_valid_confirmation_clears_the_finding_through_check_snapshot_and_guard(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    made = confirm(env, finding)
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    applied = env.report()["second_source_check"]["applied"]
    assert [a["kind"] for a in applied] == ["confirm_reported_value"]
    result = guard(env)
    assert result.ok, result.errors
    # Item 27: the public entry holds no quotation and no price.
    public = (env.prereg_dir / "base-trend-002.resolutions.toml").read_text()
    assert made["doc"]["quotations"][0]["quoted"] not in public


@pytest.mark.parametrize("case,match", [
    ("vendor_host", "vendor"),
    ("vendor_subdomain", "vendor"),
    ("kibot_host", "vendor"),
    ("kibot_subdomain", "vendor"),
    ("replacement", "replacement digest differs from the delivered bar"),
    ("symbol", "the stated symbol differs from the finding"),
    ("session", "the stated session differs from the finding"),
    ("field", "the stated field differs from the finding"),
    ("no_file", "the private quotation file is missing"),
    ("wrong_sha", "the private quotation file digest differs from quotation_sha256"),
    ("other_finding", "names another finding digest"),
    ("not_in_copy", "the quotation is absent from the saved copy"),
    ("two_numbers", "exactly 1 complete number"),
    ("inside_number", "exactly 1 complete number"),
    ("names_high", "names another price field (high)"),
    ("multiplier", "the quoted number times the share multiplier is not the delivered value"),
    ("reviewer_is_author", "the reviewer is the author"),
    ("empty_author", "entry.author: must be a non-empty string"),
])
def test_19_confirmation_refusals(tmp_path, monkeypatch, case, match):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    value = str(bar.close.quantize(D("0.01")))
    kw = {}
    if case == "vendor_host":
        kw["host"] = "https://eodhd.com/history"
    elif case == "vendor_subdomain":
        kw["host"] = "https://www.eodhd.com/history"
    elif case == "kibot_host":
        kw["host"] = "https://kibot.com/history"
    elif case == "kibot_subdomain":
        kw["host"] = "https://api.kibot.com/history"
    elif case == "replacement":
        kw["replacement"] = "0" * 64
    elif case == "symbol":
        kw["symbol"] = "IVV"
    elif case == "session":
        kw["session"] = (DAY + timedelta(days=1)).isoformat()
    elif case == "field":
        kw["field"] = "open"
    elif case == "no_file":
        kw["write_file"] = False
        kw["quotation_sha"] = "a" * 64
    elif case == "wrong_sha":
        kw["quotation_sha"] = "b" * 64
        (env.research / "acceptance").mkdir(parents=True, exist_ok=True)
        (env.research / "acceptance" / ("b" * 64 + ".json")).write_text("{}")
    elif case == "other_finding":
        kw["doc_over"] = {"finding_digest": "c" * 64}
    elif case == "not_in_copy":
        kw["quoted"] = "999.99"
        kw["copy_text"] = f"Date | Close\n{DAY} | {value}\n"
    elif case == "two_numbers":
        kw["copy_text"] = f"Date | Close\n{DAY} | {value} 12.00\n"
        kw["quoted"] = f"{value} 12.00"
    elif case == "inside_number":
        kw["copy_text"] = f"Date | Close\n{DAY} | 1{value}\n"
        kw["quoted"] = value
    elif case == "names_high":
        kw["copy_text"] = f"Date | Close\n{DAY} | high {value}\n"
        kw["quoted"] = f"high {value}"
    elif case == "multiplier":
        kw["multiplier"] = "2"
    elif case == "reviewer_is_author":
        kw["reviewer"] = "irbux"
    elif case == "empty_author":
        kw["author"] = ""
    confirm(env, finding, **kw)
    _refused(env, match)


@pytest.mark.parametrize("case,match", [
    ("no_header", "no record of the quoted cell"),
    ("high_cell", "does not name the field close (it names ['high'])"),
    ("adjusted_cell", "it names ['adjusted_close']"),
    ("header_not_in_copy", "the recorded header of the quoted cell is absent from the saved copy"),
    ("filing_no_period", "a filing record holds exactly kind, heading and period"),
    ("unsupported_multiplier", "the attested share multiplier differs from the entry"),
    ("no_share_basis", "the attestation states no share basis for a multiplier other than 1"),
    ("no_attestation", "no reviewer attestation"),
    ("attestation_field", "the attestation names another field"),
    ("attestation_reviewer", "the attestation is not by the independent reviewer"),
])
def test_criteria_1_to_5_the_cell_record_and_the_attestation(tmp_path, monkeypatch, case, match):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    value = str(bar.close.quantize(D("0.01")))
    table = f"Date | Open | High | Low | Close | Adj Close\n{DAY} | 1.00 | 2.00 | 0.50 | {value} | 9.99\n"
    kw = {"copy_text": table}
    if case == "no_header":
        kw["doc_over"] = None
        kw["cell"] = {"kind": "none"}
    elif case == "high_cell":
        kw["cell"] = {"kind": "column_header", "label": "High"}
    elif case == "adjusted_cell":
        kw["cell"] = {"kind": "column_header", "label": "Adj Close"}
    elif case == "header_not_in_copy":
        kw["cell"] = {"kind": "column_header", "label": "Closing price"}
    elif case == "filing_no_period":
        kw["cell"] = {"kind": "filing", "heading": "Close"}
    elif case == "unsupported_multiplier":
        half = (bar.close / 2).quantize(D("0.01"))
        kw["copy_text"] = f"Date | Close\n{DAY} | {half}\n"
        kw["quoted"] = str(half)
        kw["multiplier"] = "2"
        kw["att"] = {"reviewer": "qa", "field": "close", "share_basis": "pre-split shares",
                     "share_multiplier": "3"}
    elif case == "no_share_basis":
        half = (bar.close / 2).quantize(D("0.01"))
        kw["copy_text"] = f"Date | Close\n{DAY} | {half}\n"
        kw["quoted"] = str(half)
        kw["multiplier"] = "2"
        kw["att"] = {"reviewer": "qa", "field": "close", "share_basis": " ", "share_multiplier": "2"}
    elif case == "no_attestation":
        kw["att"] = {"reviewer": "qa"}
    elif case == "attestation_field":
        kw["att"] = {"reviewer": "qa", "field": "open", "share_basis": "x", "share_multiplier": "1"}
    elif case == "attestation_reviewer":
        kw["att"] = {"reviewer": "someone", "field": "close", "share_basis": "x", "share_multiplier": "1"}
    confirm(env, finding, **kw)
    _refused(env, match)


def test_criterion_5_a_valid_close_cell_with_no_label_in_the_quotation_passes(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    value = str(bar.close.quantize(D("0.01")))
    table = f"Date | Open | High | Low | Close\n{DAY} | 1.00 | 2.00 | 0.50 | {value}\n"
    confirm(env, finding, copy_text=table, quoted=value, cell={"kind": "column_header", "label": "Close"})
    assert env.check()[0] == 0


def test_criterion_4_a_supported_multiplier_with_an_attested_basis_passes(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    half = bar.close / 2  # the quotation states the pre-split price in full precision
    confirm(env, finding, copy_text=f"Date | Close\n{DAY} | {half}\n", quoted=str(half), multiplier="2")
    assert env.check()[0] == 0


def test_criterion_1_a_filing_heading_and_period_record_passes(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    value = str(env.bar(SYM, DAY).close.quantize(D("0.01")))
    copy = f"Daily closing price\nPeriod: {DAY.isoformat()}\nNAV and market price\n{value}\n"
    confirm(env, finding, copy_text=copy, quoted=value,
            cell={"kind": "filing", "heading": "Daily closing price", "period": f"Period: {DAY.isoformat()}"})
    assert env.check()[0] == 0


def test_item_a_a_quoted_low_cannot_prove_a_close(tmp_path, monkeypatch):
    """The recorded header binds the quotation to its field: the low of the same row has
    the same number as the close, but a Low cell cannot prove the close."""
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    value = str(env.bar(SYM, DAY).close.quantize(D("0.01")))
    confirm(env, finding, copy_text=f"Date | Low | Close\n{DAY} | {value} | {value}\n", quoted=value,
            cell={"kind": "column_header", "label": "Low"})
    _refused(env, "does not name the field close (it names ['low'])")


def test_17_a_missing_kibot_bar_needs_2_confirmations(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, kibot_drop={SYM: (DAY,)})
    missing = env.findings(reason="missing_kibot_bar")
    assert sorted(i.inputs["field"] for i in missing) == ["close", "open"]
    rc, out, _ = env.check()
    assert rc == 64 and out.count("reason missing_kibot_bar") == 2
    by_field = {i.inputs["field"]: i for i in missing}
    confirm(env, by_field["open"])
    rc, out, _ = env.check()
    assert rc == 64 and out.count("reason missing_kibot_bar") == 1
    confirm(env, by_field["close"])
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


def test_17_a_correct_fact_does_not_clear_a_missing_kibot_bar(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, kibot_drop={SYM: (DAY,)})
    close = {i.inputs["field"]: i for i in env.findings(reason="missing_kibot_bar")}["close"]
    bar = env.bar(SYM, DAY)
    correct(env, close.record_digest, SYM, DAY, "close", str((bar.close + D("0.01")).quantize(D("0.01"))))
    rc, out, _ = env.check()
    assert rc == 64
    assert "reason missing_kibot_bar" in out


def test_18_snapshot_refuses_an_unresolved_finding_with_no_price(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    bar = env.bar(SYM, DAY)
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64
        assert "check 12" in out and str(bar.close) not in out
    assert not (env.research / "snapshots" / "vintage-1").exists()


def test_20_a_close_correction_with_only_a_check_12_flag_clears_the_close_finding(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    new = (bar.close * D("0.95")).quantize(D("0.01"))
    new = max(min(new, bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    rc, out, _ = env.check()
    assert rc == 64
    assert "field open reason price_gap" in out and "field close" not in out


def _open_gap(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.98"), close_factor=D("1"))
    finding = env.findings(reason="price_gap", field="open")[0]
    bar = env.bar(SYM, DAY)
    new = max(min((bar.open * D("0.98")).quantize(D("0.01")), bar.high), bar.low)
    return env, finding, bar, new


def test_21_an_open_correction_with_a_check_12_flag_is_applied(tmp_path, monkeypatch):
    env, finding, bar, new = _open_gap(tmp_path, monkeypatch)
    correct(env, finding.record_digest, SYM, DAY, "open", str(new))
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    report = env.report()
    corr = report["corrections"][0]
    assert (corr["field"], corr["new_value"]) == ("open", str(new))
    assert guard(env).ok


@pytest.mark.parametrize("case,match", [
    ("outside_range", "the corrected value is outside the bar's low and high"),
    ("one_host", "two independent sources on different hosts are required"),
    ("same_publisher", "two independent sources on different hosts are required"),
    ("kibot_host", "vendor"),
    ("one_cent", "the quotation does not state the replacement to the cent"),
    ("no_replacement", "no replacement"),
    ("reviewer_is_author", "the correction is incomplete"),
    ("other_replacement", "the quotation does not state the replacement to the cent"),
])
def test_21_open_correction_refusals(tmp_path, monkeypatch, case, match):
    env, finding, bar, new = _open_gap(tmp_path, monkeypatch)
    kw = {}
    value = str(new)
    if case == "outside_range":
        value = str((bar.high + D("1")).quantize(D("0.01")))
    elif case == "one_host":
        kw["hosts"] = ("https://alpha.example/a", "https://alpha.example/b")
    elif case == "same_publisher":
        kw["hosts"] = ("https://www.alpha.example/a", "https://data.alpha.example/b")
    elif case == "kibot_host":
        kw["hosts"] = ("https://alpha.example/a", "https://www.kibot.com/b")
    elif case == "one_cent":
        kw["quoted_values"] = (value, str(new + D("0.01")))
    elif case == "no_replacement":
        kw["write_replacement"] = False
    elif case == "reviewer_is_author":
        kw["reviewer"] = "irbux"
    elif case == "other_replacement":
        # Criterion 14: both sources state 1 price; the file holds another price inside
        # the low and the high, with a correct SHA-256 and a correct replacement digest.
        other = new + D("0.01") if new + D("0.01") <= bar.high else new - D("0.01")
        kw["quoted_values"] = (value, value)
        kw["doc_over"] = {"replacement": str(other)}
        kw["replacement"] = bar_digest(replace(bar, open=other))
    correct(env, finding.record_digest, SYM, DAY, "open", value, **kw)
    rc, out, _ = env.check()
    assert rc == 64
    assert match in out, out


def test_21_an_open_correction_with_no_check_12_flag_is_refused(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)  # only the close has a finding
    close = env.findings(reason="price_gap", field="close")[0]
    bar = env.bar(SYM, DAY)
    correct(env, close.record_digest, SYM, DAY, "open", str(bar.open.quantize(D("0.01"))),
            entry_field="open")
    rc, out, _ = env.check()
    assert rc == 64
    assert "field" in out and "check 12" in out


def _close_gap(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)  # only the close has a finding
    finding = env.findings(reason="price_gap", field="close")[0]
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    return env, finding, new


@pytest.mark.parametrize("case,match", [
    ("no_header", "no record of the quoted cell"),
    ("high_cell", "does not name the field close (it names ['high'])"),
    ("unsupported_multiplier", "the attested share multiplier differs from the entry"),
    ("entry_multiplier", "a correction takes no share multiplier"),
])
def test_criterion_5_close_correction_refusals_of_the_cell_record_and_the_attestation(
        tmp_path, monkeypatch, case, match):
    """The SPY cases of criterion 5 for a correction, as test 19 has them for a confirmation."""
    from tests.support.bt002 import attestation
    env, finding, new = _close_gap(tmp_path, monkeypatch)
    kw = {}
    if case == "no_header":
        kw["cells"] = [{"kind": "none"}, None]
    elif case == "high_cell":
        # The High and the Close of the row hold the same number: only the cell record
        # binds the quotation to its field.
        kw["cells"] = [{"kind": "column_header", "label": "High"}, None]
        kw["copy_texts"] = [f"Date | High | Close\n{DAY} | {new} | {new}\n", None]
    elif case == "unsupported_multiplier":
        kw["doc_over"] = {"attestation": attestation("close", multiplier="2", share_basis="pre-split shares")}
    correct(env, finding.record_digest, SYM, DAY, "close", str(new), **kw)
    if case == "entry_multiplier":
        path = env.prereg_dir / "base-trend-002.resolutions.toml"
        path.write_text(path.read_text().replace('field = "close"', 'field = "close"\nshare_multiplier = "2"'))
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert match in out, out
        assert "field close reason price_gap" in out  # the finding stays blocking
    assert not (env.research / "snapshots" / "vintage-1").exists()


def test_criterion_5_a_close_correction_with_a_bare_close_quotation_passes_preview_snapshot_and_guard(
        tmp_path, monkeypatch):
    env, finding, new = _close_gap(tmp_path, monkeypatch)
    made = correct(env, finding.record_digest, SYM, DAY, "close", str(new))
    assert all(q["quoted"] == str(new) and q["cell"] == {"kind": "column_header", "label": "Close"}
               for q in made["doc"]["quotations"])
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    corr = env.report()["corrections"][0]
    assert (corr["field"], corr["new_value"]) == ("close", str(new))
    result = guard(env)
    assert result.ok, result.errors


def test_15_a_correction_stores_the_cent_and_a_confirmation_keeps_the_delivered_value(tmp_path, monkeypatch):
    # The delivered close and open have fractional cents (PR #11 review round 1, nit 6).
    def fractional(b):
        o = b.open.quantize(D("0.01")) + D("0.0037")
        c = b.close.quantize(D("0.01")) + D("0.0063")
        return replace(b, open=o, close=c, high=max(b.high, o, c) + D("0.5"),
                       low=min(b.low, o, c) - D("0.5"), vendor_adj_close=c)
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.98"), source_changes={(SYM, DAY): fractional})
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    assert bar.close.as_tuple().exponent == -4 and bar.open.as_tuple().exponent == -4
    new = max(min((bar.open * D("0.98")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["open"].record_digest, SYM, DAY, "open", str(new))
    confirm(env, found["close"])
    rc, out, _ = env.check()
    assert rc == 0, out
    final = env.result()["history"].bar_on(SYM, DAY)
    assert final.open == new and final.open.as_tuple().exponent == -2
    assert final.close == bar.close and str(final.close) == str(bar.close)


@pytest.mark.parametrize("bar_class", ["no_trade", "no_eligible_price"])
def test_31_a_vendor_bar_without_a_price_blocks(tmp_path, monkeypatch, bar_class):
    volume = D(0) if bar_class == "no_trade" else D(100)
    changes = {(SYM, DAY): lambda b: Bar(b.day, bar_class, volume=volume, vendor_adj_close=b.vendor_adj_close)}
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"changes": changes})
    found = env.findings(symbol=SYM)
    reasons = [i.inputs["reason"] for i in found if i.day == DAY]
    assert reasons == ["vendor_bar_without_price"]
    rc, out, _ = env.check()
    assert rc == 64 and "reason vendor_bar_without_price" in out
    # No entry clears it: a confirmation has no delivered value.
    confirm_like = found[0]
    from tests.support.bt002 import entry_toml
    env.append(entry_toml(kind="confirm_reported_value", record_digest=confirm_like.record_digest,
                          source_url="https://prices.example/x",
                          independent_source="https://prices.example/x 2026-12-12 sha256:" + "0" * 64,
                          reviewer="qa", replacement_digest="0" * 64, author="irbux", symbol=SYM,
                          session=DAY.isoformat(), field="close", share_multiplier="1",
                          quotation_sha256="0" * 64))
    rc, out, _ = env.check()
    assert rc == 64 and "a vendor bar without a price has no delivered value to confirm" in out


@pytest.mark.parametrize("bar_class", ["no_trade", "no_eligible_price"])
def test_31_a_priceless_bar_with_no_kibot_row_gives_2_findings(tmp_path, monkeypatch, bar_class):
    volume = D(0) if bar_class == "no_trade" else D(100)
    changes = {(SYM, DAY): lambda b: Bar(b.day, bar_class, volume=volume, vendor_adj_close=b.vendor_adj_close)}
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"changes": changes}, kibot_drop={SYM: (DAY,)})
    found = [i for i in env.findings(symbol=SYM) if i.day == DAY]
    assert sorted((i.inputs["field"], i.inputs["reason"]) for i in found) == [
        ("close", "missing_kibot_bar"), ("open", "missing_kibot_bar")]
    for finding in found:
        confirm_entry = finding
        from tests.support.bt002 import entry_toml
        env.append(entry_toml(kind="confirm_reported_value", record_digest=confirm_entry.record_digest,
                              source_url="https://prices.example/x",
                              independent_source="https://prices.example/x 2026-12-12 sha256:" + "0" * 64,
                              reviewer="qa", replacement_digest=bar_digest(env.bar(SYM, DAY)),
                              author="irbux", symbol=SYM, session=DAY.isoformat(),
                              field=finding.inputs["field"], share_multiplier="1",
                              quotation_sha256="0" * 64))
    rc, out, _ = env.check()
    assert rc == 64 and out.count("reason missing_kibot_bar") == 2
    counts = env.result()["raw_report"].second_source_counts[SYM]["2006"]
    assert counts[bar_class] == 1 and counts["in_band"] + counts["price_gap"] <= 2 * counts["regular"]


def test_32_a_confirmed_open_and_a_corrected_close_on_1_bar(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    confirm(env, found["open"])
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    assert guard(env).ok


def test_32_an_open_and_a_joined_close_correction_on_1_bar_pass_the_guard(tmp_path, monkeypatch):
    """A large move of the close and open and close gaps on 1 bar. The close correction
    joins the check-3 flag, which binds the delivered open too: the guard restores both
    corrected fields before it computes the flag (review round 1, point 3)."""
    def jump(b):
        c = (b.close * D("1.30")).quantize(D("0.0001"))
        return replace(b, close=c, high=max(b.high, c), vendor_adj_close=c)
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.98"), close_factor=1 / D("1.30"),
                   source_changes={(SYM, DAY): jump})
    digest3 = _check3_digest(env)
    bar = env.bar(SYM, DAY)
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    assert set(found) == {"open", "close"}
    new = {"open": bar.open * D("0.98"), "close": bar.close / D("1.30")}
    for field, issue in found.items():
        value = max(bar.low, min(new[field].quantize(D("0.01")), bar.high))
        assert value != getattr(bar, field)
        correct(env, issue.record_digest, SYM, DAY, field, str(value))
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    applied = {a["field"]: a for a in env.report()["second_source_check"]["applied"]}
    assert applied["close"]["finding_digests"] == [found["close"].record_digest, digest3]
    assert len(env.report()["corrections"]) == 2
    result = guard(env)
    assert result.ok, result.errors


def test_34_2_entries_for_1_finding_are_both_refused(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    confirm(env, finding)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, finding.record_digest, SYM, DAY, "close", str(new))
    rc, out, _ = env.check()
    assert rc == 64
    assert "2 entries name this finding; both are refused" in out
    assert "field close reason price_gap" in out


def _move_env(tmp_path, monkeypatch, *, close_gap):
    """A SPY bar with a check-3 large move (a 30% jump of the close only on DAY) and, when
    ``close_gap``, a Kibot close that differs from the vendor close by more than 1%."""
    def jump(b):
        c = (b.close * D("1.30")).quantize(D("0.0001"))
        return replace(b, close=c, high=max(b.high, c), vendor_adj_close=c)
    env = passing_env(tmp_path, monkeypatch, fetch=False, source_kwargs={"changes": {(SYM, DAY): jump}})
    original = env.src.fetch_bars(SYM, DAY, DAY)[0]
    if not close_gap:
        # Kibot states the vendor values: only the check-3 flag remains.
        second = write_kibot(env.research, env.src, env.p)
    else:
        base = env.src.fetch_bars.__func__  # noqa: F841 (documentation only)
        true_close = (original.close / D("1.30")).quantize(D("0.01"))
        second = write_kibot(env.research, env.src, env.p, changes={SYM: {DAY: (original.open, true_close)}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    return env, original


def _check3_digest(env):
    res = env.result()
    flags = [i for i in res["raw_report"].issues if i.check == 3 and i.symbol == SYM and i.day == DAY]
    assert flags, "the synthetic jump must give a check-3 flag"
    return flags[0].record_digest


def test_35_an_open_correction_never_clears_a_check_3_flag(tmp_path, monkeypatch):
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=False)
    digest = _check3_digest(env)
    correct(env, digest, SYM, DAY, "open", str(bar.open.quantize(D("0.01"))))
    rc, out, _ = env.check()
    assert rc == 64
    assert "check 3" in out


def test_35_and_criterion_13_1_close_correction_clears_the_check_3_and_check_12_findings(tmp_path, monkeypatch):
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=True)
    digest3 = _check3_digest(env)
    gap = env.findings(reason="price_gap", symbol=SYM, field="close")
    assert len(gap) == 1
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    correct(env, digest3, SYM, DAY, "close", str(true_close))
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    report = env.report()
    finding = report["second_source_check"]["findings"][0]
    applied = report["second_source_check"]["applied"][0]
    assert finding["dispositions"][0]["entry_digest"] == applied["entry_digest"]
    assert sorted(applied["finding_digests"]) == sorted([digest3, gap[0].record_digest])
    result = guard(env)
    assert result.ok, result.errors


def test_criterion_12_and_13_a_check_3_entry_with_a_kibot_source_is_refused(tmp_path, monkeypatch):
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=True)
    digest3 = _check3_digest(env)
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    correct(env, digest3, SYM, DAY, "close", str(true_close),
            hosts=("https://alpha.example/q", "https://www.kibot.com/q"))
    rc, out, _ = env.check()
    assert rc == 64
    assert "vendor" in out


def test_criterion_12_a_check_12_entry_with_a_kibot_source_is_refused(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, finding.record_digest, SYM, DAY, "close", str(new),
            hosts=("https://kibot.com/q", "https://alpha.example/q"))
    rc, out, _ = env.check()
    assert rc == 64 and "vendor" in out


def test_36_a_cleared_field_stays_cleared_after_a_supported_correction(tmp_path, monkeypatch):
    """The correction is supported by 2 sources and stays more than 1% from Kibot."""
    env = _gap_env(tmp_path, monkeypatch, close_factor=D("0.90"))
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.97")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, finding.record_digest, SYM, DAY, "close", str(new))
    rc, out, _ = env.check()
    assert rc == 0, out


def test_36_a_correction_that_makes_a_new_large_move_on_the_next_bar_blocks(tmp_path, monkeypatch):
    def deep_low(b):
        return replace(b, low=(b.close * D("0.60")).quantize(D("0.0001")))
    env = _gap_env(tmp_path, monkeypatch, close_factor=D("0.70"), source_changes={(SYM, DAY): deep_low})
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    new = (bar.close * D("0.70")).quantize(D("0.01"))
    assert bar.low <= new <= bar.high
    correct(env, finding.record_digest, SYM, DAY, "close", str(new))
    rc, out, _ = env.check()
    assert rc == 64
    assert "check 3" in out


@pytest.mark.parametrize("key", ["quoted", "quoted_2", "corrected_close", "corrected_open"])
def test_40_schema_8_refuses_the_public_quotation_and_price_keys(tmp_path, key):
    p = load_registration(PREREG / "base-trend-002.toml")
    path = tmp_path / "base-trend-002.resolutions.toml"
    path.write_text(f'schema = "trada/prereg-resolutions/1"\nregistration = "base-trend-002"\n'
                    '[[entry]]\nkind = "confirm_reported_value"\nrecord_digest = "' + "a" * 64 + '"\n'
                    'source_url = "https://x.example"\nindependent_source = "x 2026-12-12"\n'
                    'reviewer = "qa"\nreplacement_digest = "' + "b" * 64 + '"\nauthor = "irbux"\n'
                    f'{key} = "23.34"\n')
    with pytest.raises(PreregError, match=key):
        load_resolutions(path, registration_schema=p.schema)


def test_40_schema_8_accepts_quotation_sha256(tmp_path):
    p = load_registration(PREREG / "base-trend-002.toml")
    path = tmp_path / "base-trend-002.resolutions.toml"
    path.write_text(f'schema = "trada/prereg-resolutions/1"\nregistration = "base-trend-002"\n'
                    '[[entry]]\nkind = "confirm_reported_value"\nrecord_digest = "' + "a" * 64 + '"\n'
                    'source_url = "https://x.example"\nindependent_source = "x 2026-12-12"\n'
                    'reviewer = "qa"\nreplacement_digest = "' + "b" * 64 + '"\nauthor = "irbux"\n'
                    'symbol = "SPY"\nsession = "2006-07-12"\nfield = "close"\nshare_multiplier = "1"\n'
                    'quotation_sha256 = "' + "c" * 64 + '"\n')
    entries = load_resolutions(path, registration_schema=p.schema).entries
    assert entries[0].quotation_sha256 == "c" * 64


def test_shipped_resolutions_cover_the_reviewed_findings_and_keep_fetch_authorized(tmp_path: Path) -> None:
    paths = registration_paths(PREREG, "base-trend-002")
    registration = load_registration(paths.registration)
    assert registration.schema == REGISTRATION_SCHEMA_8
    approval = load_approval(paths.approval)
    resolutions = load_resolutions(paths.resolutions, registration_schema=registration.schema)
    check_registration_names(registration, approval=approval, resolutions=resolutions)
    assert sha256_hex(resolutions.initial_bytes) == approval.resolutions_initial_sha256

    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = registration.sizing
    config = SizingConfig(sizing.headroom, sizing.rebalance_band, sizing.min_order_notional_usd,
                          sizing.share_mode, sizing.quantity_step)
    errors, _ = check_fetch_authorization(
        prereg_dir=PREREG, research_dir=tmp_path, package_dir=PKG, registration_id=registration.id,
        limits=limits, sizing_config=config, need_ledger=False,
    )
    assert errors == []

    entries = resolutions.entries
    assert len(entries) == len({e.record_digest for e in entries}) == 51
    assert all(e.valid() and e.reviewer == "trada-reviewer" and e.reviewer != e.author for e in entries)
    confirmations = [e for e in entries if e.kind == "confirm_reported_value"]
    moves = [e for e in confirmations if e.field == ""]
    assert len(moves) == 2 and all(e.quotation_sha256 == "" for e in moves)
    splits = [e for e in entries if e.kind == "supply_missing_fact"]
    assert Counter(e.author for e in splits) == {"trada-sme": 4, "irbux": 1}
    assert all(e.announcement_evidence_kind == "date_only" for e in splits)
    corrections = [e for e in entries if e.kind == "correct_fact"]
    assert len(corrections) == 1
    gaps = [e for e in confirmations if e.field in {"open", "close"}]
    assert Counter(e.share_multiplier for e in gaps) == {"3": 6, "2": 2, "1": 35}
    hashes = {e.quotation_sha256 for e in splits + corrections + gaps}
    assert len(hashes) == 49 and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)


def test_40_the_shipped_resolutions_file_holds_no_quotation_key_and_no_decimal():
    import re
    import tomllib
    text = (PREREG / "base-trend-002.resolutions.toml").read_text()
    doc = tomllib.loads(text)
    for entry in doc.get("entry", []):
        assert not {"quoted", "quoted_2", "corrected_close", "corrected_open"} & set(entry)
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert re.search(r"(?<![\w.])\d+\.\d+(?![\w.])", body) is None


def test_40_schema_7_still_accepts_its_price_keys():
    p = load_registration(PREREG / "base-trend-001.toml")
    assert p.schema == "trada/prereg/7"
    load_resolutions(PREREG / "base-trend-001.resolutions.toml", registration_schema=p.schema)


def _two_gaps(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    return env, found, bar


def test_the_refusal_prints_the_raw_digests_after_a_correction_of_the_other_field(tmp_path, monkeypatch):
    env, found, bar = _two_gaps(tmp_path, monkeypatch)
    rc, out, _ = env.check()
    assert rc == 64
    line = next(x for x in out.splitlines() if "field open" in x)
    assert f"record {found['open'].record_digest}" in line
    assert f"unchanged {bar_digest(bar)}" in line
    # The entry made from the printed digests passes preview, snapshot and guard.
    confirm(env, found["open"])
    commit(env.repo, "entries")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    assert guard(env).ok


def test_a_confirmation_of_the_final_row_digest_is_refused_before_the_snapshot(tmp_path, monkeypatch):
    env, found, bar = _two_gaps(tmp_path, monkeypatch)
    res = env.result()
    final = next(i for i in res["report"].issues if i.check == 12 and i.inputs["field"] == "open")
    assert final.record_digest != found["open"].record_digest
    confirm(env, final, replacement=bar_digest(res["history"].bar_on(SYM, DAY)))
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert f"record {found['open'].record_digest}" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()


def test_2_corrections_on_1_bar_give_the_same_bar_and_report_in_both_file_orders(tmp_path, monkeypatch):
    """Compares the corrected bar and 3 report blocks (corrections, second_source_check,
    fixed_close), not the full report."""
    results, reports = [], []
    for order in ("open_first", "close_first"):
        env = _gap_env(tmp_path / order, monkeypatch, open_factor=D("0.98"), close_factor=D("0.98"))
        found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
        bar = env.bar(SYM, DAY)
        steps = [(f, max(min((getattr(bar, f) * D("0.98")).quantize(D("0.01")), bar.high), bar.low))
                 for f in ("open", "close")]
        if order == "close_first":
            steps.reverse()
        for field, value in steps:
            correct(env, found[field].record_digest, SYM, DAY, field, str(value))
        final = env.result()["history"].bar_on(SYM, DAY)
        results.append((final.open, final.close, bar_digest(final)))
        commit(env.repo, "entries")
        accept(env)
        doc = env.report()
        reports.append((doc["corrections"], doc["second_source_check"], doc["fixed_close"]))
    assert results[0] == results[1]
    for (a, b) in zip(*reports):
        # The reviewer and the private copies differ only in the saved-copy hashes,
        # which are equal here because the copies are equal.
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert [c["field"] for c in reports[0][0]] == ["close", "open"]


def test_to_cent_is_half_up_in_any_decimal_context():
    import decimal
    from trada.data.quality import to_cent
    with decimal.localcontext() as ctx:
        ctx.rounding = decimal.ROUND_HALF_EVEN
        assert to_cent(D("23.345")) == D("23.35")
        assert to_cent(D("23.355")) == D("23.36")
        assert to_cent(D("23.3449")) == D("23.34")


def _odd_cent(value):
    cent = value.quantize(D("0.01"))
    return cent if int(cent * 100) % 2 else cent + D("0.01")


def test_a_correction_quotation_a_half_cent_below_rounds_half_up(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.98"), close_factor=D("1"))
    finding = env.findings(reason="price_gap", field="open")[0]
    bar = env.bar(SYM, DAY)
    new = _odd_cent(max(min(bar.open * D("0.98"), bar.high - D("0.02")), bar.low + D("0.02")))
    half = str(new - D("0.005"))  # half-even gives new - 0.01; half-up gives new
    correct(env, finding.record_digest, SYM, DAY, "open", str(new), quoted_values=(half, half))
    rc, out, _ = env.check()
    assert rc == 0, out


def test_a_confirmation_quotation_a_half_cent_below_rounds_half_up(tmp_path, monkeypatch):
    def odd_close(b):
        c = _odd_cent(b.close)
        return replace(b, close=c, high=max(b.high, c), low=min(b.low, c), vendor_adj_close=c)
    env = _gap_env(tmp_path, monkeypatch, source_changes={(SYM, DAY): odd_close})
    finding = env.findings(reason="price_gap", field="close")[0]
    bar = env.bar(SYM, DAY)
    half = str(bar.close - D("0.005"))
    confirm(env, finding, copy_text=f"Date | Close\n{DAY} | {half}\n", quoted=half)
    rc, out, _ = env.check()
    assert rc == 0, out


def test_a_valid_open_correction_applies_and_the_check_3_flag_stays_blocking(tmp_path, monkeypatch):
    """The bar has a check-3 large move (the close) and a measured open gap. A valid open
    correction clears the open finding; the check-3 flag of the bar stays blocking."""
    from tests.support.bt002 import capture, passing_env, write_evidence, write_kibot

    def jump(b):
        c = (b.close * D("1.30")).quantize(D("0.0001"))
        return replace(b, close=c, high=max(b.high, c), low=(b.low * D("0.90")).quantize(D("0.0001")),
                       vendor_adj_close=c)
    env = passing_env(tmp_path, monkeypatch, fetch=False, source_kwargs={"changes": {(SYM, DAY): jump}})
    bar = env.src.fetch_bars(SYM, DAY, DAY)[0]
    true_open = (bar.open * D("0.95")).quantize(D("0.01"))
    assert bar.low <= true_open <= bar.high
    second = write_kibot(env.research, env.src, env.p, changes={SYM: {DAY: (true_open, bar.close)}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    res = env.result()
    flags3 = [i for i in res["raw_report"].issues if i.check == 3 and i.symbol == SYM and i.day == DAY]
    gap = env.findings(reason="price_gap", symbol=SYM, field="open")
    assert flags3 and len(gap) == 1
    correct(env, gap[0].record_digest, SYM, DAY, "open", str(true_open))
    rc, out, _ = env.check()
    assert rc == 64
    assert f"{SYM} {DAY} check 3" in out
    assert "field open" not in out and "refused: resolution" not in out
    final = env.result()["history"].bar_on(SYM, DAY)
    assert final.open == true_open
