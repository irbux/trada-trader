"""Check 12, the EEM control, the Kibot input and field evidence 2 (base-trend-002).

Draft 3.4 tests 14 to 16, 22 to 30, 37 and 38, and criterion 18. All data is synthetic:
the Kibot rows are written from the delivered bars, and a test changes 1 value or 1 row.
Each test fails on 2dd7f54, where no schema-8 fetch path exists.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.bars import Bar, History, regular_bar
from trada.data.quality import check_fixed_close, check_second_source, gross_error
from trada_fetch.second_source import load_second_source, SecondSourceError

from tests.support.bt002 import (
    accept,
    CAL,
    capture,
    commit,
    confirm,
    correct,
    FIXED_CLOSE,
    FIXED_DAY,
    FIXED_SYMBOL,
    kibot_bytes,
    passing_env,
    receipt_for,
    sha,
    write_evidence,
    write_kibot,
)


DAY = date(2006, 7, 12)  # a mid-year session with no event


@pytest.mark.parametrize("source,second,flag", [
    ("101.00", "100.00", False), ("99.00", "100.00", False), ("100.00", "100.00", False),
    ("101.01", "100.00", True), ("98.99", "100.00", True),
    # 101.005 is 1.005% of the second source: a flag, although the vendor value as the
    # denominator (0.995%) would pass it. The denominator is the second source.
    ("101.005", "100.00", True),
    ("122.2155", "123.45", False), ("124.6845", "123.45", False),
    ("122.21549", "123.45", True), ("124.68451", "123.45", True),
])
def test_15_the_limit_is_inclusive_relative_to_the_second_source(source, second, flag):
    assert gross_error(D(source), D(second), D("100")) is flag


def test_15_check_12_uses_exact_decimals_and_one_limit_for_open_and_close():
    history = History(calendar=CAL, start=DAY, bars={"SPY": (regular_bar(
        DAY, D("101.005"), D("102"), D("98"), D("101.00"), D(1), D("101.00")),)})
    issues, counts = check_second_source(history, {"SPY": {DAY: (D("100.00"), D("100.00"))}}, D("100"))
    assert [(i.inputs["field"], i.inputs["reason"]) for i in issues] == [("open", "price_gap")]
    assert counts["SPY"]["2006"]["in_band"] == 1 and counts["SPY"]["2006"]["price_gap"] == 1


def _eem(close):
    return History(calendar=CAL, start=FIXED_DAY, bars={FIXED_SYMBOL: (regular_bar(
        FIXED_DAY, D("23.5"), D("25"), D("23"), D(close), D(1), D(close)),)})


@pytest.mark.parametrize("close,ok", [("23.34", True), ("23.340", True), ("23.341", False),
                                      ("23.35", False)])
def test_14_fixed_close_compares_exact_decimals(close, ok):
    assert (check_fixed_close(_eem(close), FIXED_SYMBOL, FIXED_DAY, FIXED_CLOSE) is None) is ok


def test_14_fixed_close_fails_on_a_missing_or_priceless_bar():
    empty = History(calendar=CAL, start=FIXED_DAY, bars={FIXED_SYMBOL: ()})
    assert "has no EEM bar" in check_fixed_close(empty, FIXED_SYMBOL, FIXED_DAY, FIXED_CLOSE)
    priceless = History(calendar=CAL, start=FIXED_DAY, bars={FIXED_SYMBOL: (
        Bar(FIXED_DAY, "no_trade", volume=D(0)),)})
    assert "no regular close" in check_fixed_close(priceless, FIXED_SYMBOL, FIXED_DAY, FIXED_CLOSE)


def test_14_the_registered_fixed_close_passes_as_delivered(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    rc, out, err = env.check()
    assert rc == 0, out
    accept(env)
    assert env.report()["fixed_close"] == {"symbol": "EEM", "session": "2008-10-28",
                                           "value": "23.34", "outcome": "as_delivered"}


def test_14_a_close_within_1_percent_of_kibot_fails_the_control(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"fixed_close": D("23.35")})
    rc, out, _ = env.check()
    assert rc == 64
    assert "fixed-close control EEM close on 2008-10-28 is not the registered value" in out
    assert env.findings(symbol="EEM") == []  # in band: check 12 gives no finding


def test_14_a_wrong_close_with_a_valid_confirmation_fails(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"fixed_close": D("24.24")}, fetch=False)
    # Kibot gives 23.24 for the close; the vendor gives 24.24 (a gap of 4.3%).
    _kibot_close(env, "EEM", FIXED_DAY, D("23.24"))
    capture(trada_fetch.main, "bars", source_obj=env.src)
    gap = env.findings(reason="price_gap", symbol="EEM", field="close")
    assert len(gap) == 1
    confirm(env, gap[0])
    rc, out, _ = env.check()
    assert rc == 64
    assert "is not the registered value" in out
    assert "unresolved" not in out  # the confirmation cleared the finding; the control failed


def test_14_a_verified_correction_to_the_fixed_close_passes(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"fixed_close": D("24.24")}, fetch=False)
    _kibot_close(env, "EEM", FIXED_DAY, D("23.24"))
    capture(trada_fetch.main, "bars", source_obj=env.src)
    gap = env.findings(reason="price_gap", symbol="EEM", field="close")[0]
    correct(env, gap.record_digest, "EEM", FIXED_DAY, "close", "23.34")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    report = env.report()
    assert report["fixed_close"]["outcome"] == "after_correct_fact"
    corr = report["corrections"][0]
    assert (corr["field"], corr["old_value"], corr["new_value"]) == ("close", "24.24", "23.34")
    # The corrected close is 43 bps from Kibot; the report keeps the raw finding.
    finding = report["second_source_check"]["findings"][0]
    assert finding["digest"] == gap.record_digest and finding["dispositions"][0]["kind"] == "correct_fact"


def _kibot_close(env, symbol, day, close):
    """Rewrite the Kibot file of 1 symbol with another close on 1 day."""
    bar = env.src.fetch_bars(symbol, day, day)[0]
    second = write_kibot(env.research, env.src, env.p, changes={symbol: {day: (bar.open, close)}})
    env.monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))


def test_16_one_bar_carries_2_findings_with_2_digests_and_1_record(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, fetch=False)
    bar = env.src.fetch_bars("SPY", DAY, DAY)[0]
    second = write_kibot(env.research, env.src, env.p,
                         changes={"SPY": {DAY: (bar.open * D("1.05"), bar.close * D("0.95"))}})
    env.monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    capture(trada_fetch.main, "bars", source_obj=env.src)
    found = env.findings(symbol="SPY")
    assert sorted(i.inputs["field"] for i in found) == ["close", "open"]
    assert len({i.record_digest for i in found}) == 2
    assert len({i.inputs["bar_digest"] for i in found}) == 1
    rc, out, _ = env.check()
    assert rc == 64
    # The refusal names the field and the reason and prints no price.
    lines = [line for line in out.splitlines() if "check 12" in line]
    assert len(lines) == 2 and all("reason price_gap" in line for line in lines)
    assert str(bar.close) not in out and str(bar.open) not in out


def _spec(tmp_path, *, rows=None, symbol="SPY", receipt=None, raw=None, name="kibot_unadjusted_daily"):
    acc = tmp_path / "acc"
    (acc / "k").mkdir(parents=True, exist_ok=True)
    rows = rows if rows is not None else [(date(2005, 1, 3), D("120"), D("121"), D("119"), D("120.5"), D(10)),
                                          (date(2005, 1, 4), D("120.5"), D("122"), D("120"), D("121"), D(10))]
    raw = raw if raw is not None else kibot_bytes(rows)
    receipt = receipt if receipt is not None else receipt_for(symbol, raw, rows)
    (acc / "k" / f"{symbol}.csv").write_bytes(raw)
    (acc / "k" / f"{symbol}.json").write_bytes(receipt)
    spec = {"name": name, "files": {symbol: {"copy": f"k/{symbol}.csv", "sha256": sha(raw),
                                             "receipt": f"k/{symbol}.json", "receipt_sha256": sha(receipt)}}}
    return spec, acc


def _load(spec, acc, symbols=("SPY",), cutoff=date(2011, 2, 1)):
    return load_second_source(spec, acc, registered_name="kibot_unadjusted_daily", symbols=symbols,
                              scope_starts={s: date(2005, 1, 3) for s in symbols},
                              scope_end=date(2011, 2, 1), cutoff=cutoff)


def test_22_a_valid_kibot_file_and_receipt_load(tmp_path):
    spec, acc = _spec(tmp_path)
    loaded = _load(spec, acc)
    assert loaded.rows["SPY"][date(2005, 1, 4)] == (D("120.5"), D("121"))
    record = loaded.inputs["SPY"]
    assert (record["requested_symbol"], record["interval"], record["adjustment"], record["rows"]) == (
        "SPY", "daily", "unadjusted=1", 2)


def _row_text(text):
    return text.encode("ascii")


@pytest.mark.parametrize("case,match", [
    ("wrong_digest", "file digest differs"),
    ("five_columns", "6 columns"),
    ("out_of_order", "dates must increase"),
    ("duplicate", "dates must increase"),
    ("zero_price", "finite and positive"),
    ("not_finite", "finite and positive"),
    ("after_cutoff", "after the cutoff"),
    ("other_symbol", "requests the symbol 'IVV'"),
    ("adjusted", "unadjusted=1"),
    ("login", "no login data"),
    ("short_range", "does not cover the vintage scope"),
    ("wrong_name", "not the registered second source"),
    ("row_count", "rows, first and last"),
])
def test_22_kibot_input_refusals(tmp_path, case, match):
    good = "01/03/2005,120,121,119,120.5,10\r\n01/04/2005,120.5,122,120,121,10\r\n"
    raw, receipt, name = None, None, "kibot_unadjusted_daily"
    url = None
    if case == "five_columns":
        raw = _row_text("01/03/2005,120,121,119,120.5\r\n")
    elif case == "out_of_order":
        raw = _row_text("01/04/2005,120,121,119,120.5,10\r\n01/03/2005,120,121,119,120.5,10\r\n")
    elif case == "duplicate":
        raw = _row_text("01/03/2005,120,121,119,120.5,10\r\n01/03/2005,120,121,119,120.5,10\r\n")
    elif case == "zero_price":
        raw = _row_text("01/03/2005,0,121,119,120.5,10\r\n")
    elif case == "not_finite":
        raw = _row_text("01/03/2005,120,121,119,NaN,10\r\n")
    elif case == "after_cutoff":
        raw = _row_text(good + "02/02/2011,120,121,119,120.5,10\r\n")
    elif case == "other_symbol":
        url = "https://api.kibot.com/?action=history&symbol=IVV&interval=daily&startdate=2005-01-03&enddate=2011-02-01&unadjusted=1"
    elif case == "adjusted":
        url = "https://api.kibot.com/?action=history&symbol=SPY&interval=daily&startdate=2005-01-03&enddate=2011-02-01"
    elif case == "login":
        url = "https://api.kibot.com/?action=history&symbol=SPY&interval=daily&startdate=2005-01-03&enddate=2011-02-01&unadjusted=1&password=x"
    elif case == "short_range":
        url = "https://api.kibot.com/?action=history&symbol=SPY&interval=daily&startdate=2006-01-03&enddate=2011-02-01&unadjusted=1"
    elif case == "wrong_name":
        name = "other_daily"
    raw = raw if raw is not None else _row_text(good)
    from trada_fetch.second_source import parse_daily_file
    try:
        parsed = parse_daily_file(raw, "SPY")
        rows = [(d, o, o, o, c, D(1)) for d, (o, c) in sorted(parsed.items())]
    except SecondSourceError:
        rows = [(date(2005, 1, 3), 0, 0, 0, 0, 0)]
    receipt = receipt_for("SPY", raw, rows, url=url)
    if case == "wrong_digest":
        receipt = receipt_for("SPY", b"other bytes", rows)
    if case == "row_count":
        receipt = json.dumps({**json.loads(receipt_for("SPY", raw, rows)), "rows": 3}).encode()
    spec, acc = _spec(tmp_path, raw=raw, receipt=receipt, name=name)
    with pytest.raises(SecondSourceError, match=match):
        _load(spec, acc)


def test_22_two_symbols_with_the_same_file_digest_are_refused(tmp_path):
    spec, acc = _spec(tmp_path, symbol="SPY")
    raw = (acc / "k" / "SPY.csv").read_bytes()
    rows = [(date(2005, 1, 3), 0, 0, 0, 0, 0), (date(2005, 1, 4), 0, 0, 0, 0, 0)]
    receipt = receipt_for("IVV", raw, rows)
    (acc / "k" / "IVV.csv").write_bytes(raw)
    (acc / "k" / "IVV.json").write_bytes(receipt)
    spec["files"]["IVV"] = {"copy": "k/IVV.csv", "sha256": sha(raw), "receipt": "k/IVV.json",
                            "receipt_sha256": sha(receipt)}
    with pytest.raises(SecondSourceError, match="same digest"):
        _load(spec, acc, symbols=("IVV", "SPY"))


def test_22_a_path_outside_the_acceptance_folder_is_refused(tmp_path):
    spec, acc = _spec(tmp_path)
    spec["files"]["SPY"]["copy"] = "../outside.csv"
    with pytest.raises(SecondSourceError, match="below the acceptance folder"):
        _load(spec, acc)


def test_22_a_bad_kibot_file_stops_fetch_check_before_any_comparison(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    path = env.research / "acceptance" / "second-source" / "IJR.csv"
    path.write_bytes(path.read_bytes() + b"x")
    rc, out, _ = env.check()
    assert rc == 64
    assert "second source: second source IJR: the file digest differs" in out
    assert "check 12" not in out


def test_23_a_changed_row_after_the_cutoff_changes_no_finding_and_no_report(tmp_path, monkeypatch):
    later = date(2011, 3, 1)
    reports = []
    for k, factor in enumerate((D("1"), D("3"))):
        changes = {("SPY", later): (lambda b, f=factor: replace(b, close=b.close * f, high=b.high * f))}
        env = passing_env(tmp_path / str(k), monkeypatch, source_kwargs={"changes": changes})
        accept(env)
        doc = env.report()
        reports.append((doc["second_source_check"], doc["fixed_close"], doc["visible_count"]))
    assert reports[0] == reports[1]


SEALED = "second source SPY: the file has a row after the cutoff 2011-02-01"


LATER_ROWS = {
    "good": "02/02/2011,123.45,125,120,124,1000",
    "dollar_price": "02/02/2011,$123.45,125,120,124,1000",
    "empty_price": "02/02/2011,,125,120,124,1000",
    "five_columns": "02/02/2011,$123.45,125,120,124",
    "date_not_real": "02/30/2011,$123.45,125,120,124,1000",
    "date_not_mm_dd_yyyy": "2011-02-02,$123.45,125,120,124,1000",
    "euro_price": "02/02/2011,\u20ac123.45,125,120,124,1000",
    "euro_date": "02/02/2011\u20ac,123.45,125,120,124,1000",
}


@pytest.mark.parametrize("case", sorted(LATER_ROWS))
def test_review_2_a_row_after_the_cutoff_gives_1_message_with_no_value(tmp_path, case):
    rows = [(date(2011, 1, 31), D("120"), D("121"), D("119"), D("120.5"), D(10)),
            (date(2011, 2, 1), D("120.5"), D("122"), D("120"), D("121"), D(10))]
    raw = kibot_bytes(rows) + (LATER_ROWS[case] + "\r\n").encode("utf-8")
    spec, acc = _spec(tmp_path, rows=rows, raw=raw)
    with pytest.raises(SecondSourceError) as caught:
        _load(spec, acc)
    assert str(caught.value) == SEALED


def test_review_2_a_bad_date_that_does_not_follow_the_cutoff_session_keeps_its_line_message(tmp_path):
    # The row follows 2011-01-31, so its date can be on or before the cutoff.
    raw = _row_text("01/31/2011,120,121,119,120.5,10\r\n02/30/2011,120,121,119,120.5,10\r\n")
    spec, acc = _spec(tmp_path, raw=raw)
    with pytest.raises(SecondSourceError, match="line 2: the date is not real"):
        _load(spec, acc)


def test_review_2_a_bad_price_before_the_cutoff_keeps_its_line_message(tmp_path):
    raw = _row_text("01/31/2011,$120,121,119,120.5,10\r\n")
    spec, acc = _spec(tmp_path, raw=raw)
    with pytest.raises(SecondSourceError, match=r"line 1: a price must be finite and positive") as caught:
        _load(spec, acc)
    assert "$120" not in str(caught.value)


@pytest.mark.parametrize("row", ["01/31/2011,\u20ac120,121,119,120.5,10", "02/01/2011,120,121,119,120.5,10 \u20ac"])
def test_review_r1_4_a_byte_that_is_not_ascii_up_to_the_cutoff_is_refused(tmp_path, row):
    raw = _row_text("01/28/2011,120,121,119,120.5,10\r\n") + (row + "\r\n").encode("utf-8")
    spec, acc = _spec(tmp_path, raw=raw)
    with pytest.raises(SecondSourceError) as caught:
        _load(spec, acc)
    assert str(caught.value) == "second source SPY: the file is not plain text"


def test_review_2_preview_and_snapshot_print_the_same_refusal_for_each_later_row(tmp_path, monkeypatch):
    """The reviewer's case: 1 row after the cutoff in the SPY file with a matching receipt
    and field evidence. Each kind of row gives the output of a good row."""
    env = passing_env(tmp_path, monkeypatch)
    spec = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    entry = spec["files"]["SPY"]
    folder = env.research / "acceptance"
    csv, receipt = (folder / entry[k] for k in ("copy", "receipt"))
    prefix, meta = csv.read_bytes(), json.loads(receipt.read_bytes())
    assert meta["last"] == "2011-02-01"
    meta.update(rows=meta["rows"] + 1, last="2011-02-02",
                url=meta["url"].replace("enddate=2011-02-01", "enddate=2011-02-02"))
    outputs = {}
    for case, row in LATER_ROWS.items():
        csv.write_bytes(prefix + (row + "\r\n").encode("utf-8"))
        meta["sha256"] = entry["sha256"] = sha(csv.read_bytes())
        receipt.write_text(json.dumps(meta))
        entry["receipt_sha256"] = sha(receipt.read_bytes())
        write_evidence(env.research, env.p, spec)
        outputs[case] = [run() for run in (env.check, env.snapshot)]
    for case, pair in outputs.items():
        assert pair == outputs["good"], case
        for rc, out, err in pair:
            assert rc == 64
            assert f"refused: second source: {SEALED}" in out
            assert "123.45" not in out + err and "line" not in out + err
    assert not (env.research / "snapshots" / "vintage-1").exists()


def test_24_the_report_reads_the_counts_from_the_verified_file(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    other = {"gld_sponsor": {"agree": 1, "of": 1531}}
    second = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second, counts=other)))
    accept(env)
    block = env.report()["reference_counts"]
    assert block["information_only"] is True and block["counts"] == other


@pytest.mark.parametrize("case", ["missing", "wrong_digest"])
def test_24_a_missing_or_wrong_count_file_is_refused(tmp_path, monkeypatch, case):
    env = passing_env(tmp_path, monkeypatch)
    second = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    kw = {"drop_counts": True} if case == "missing" else {"counts_sha": "0" * 64}
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second, **kw)))
    rc, out, _ = env.check()
    assert rc == 64 and "reference" in out


def test_25_schema_8_refuses_field_evidence_schema_1(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    second = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(
        env.research, env.p, second, schema="trada/field-evidence/1")))
    rc, out, _ = env.check()
    assert rc == 64 and "requires field evidence schema 'trada/field-evidence/2'" in out


def test_25_schema_8_refuses_a_close_form(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    second = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(
        env.research, env.p, second, extra={"close_form": "consolidated"})))
    rc, out, _ = env.check()
    assert rc == 64 and "schema 2 has no close_form" in out


def test_25_schema_7_refuses_field_evidence_schema_2(tmp_path, monkeypatch, capsys):
    from tests.support.fetch_env import _passing_fetch_env
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    path = Path(research / "field-evidence.json")
    doc = json.loads(path.read_text())
    doc["schema"] = "trada/field-evidence/2"
    path.write_text(json.dumps(doc))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert "unknown field-evidence schema" in capsys.readouterr().out


@pytest.mark.parametrize("case,match", [
    ("pending", "no verified retrieval date"), ("absent", "quotation is absent"),
    ("digest", "saved copy digest does not match"), ("fee", "fee schedule"),
])
def test_26_the_schema_2_verifier_keeps_the_4_field_checks(tmp_path, monkeypatch, case, match):
    env = passing_env(tmp_path, monkeypatch)
    path = env.research / "field-evidence.json"
    doc = json.loads(path.read_text())
    entry = doc["fields"]["close"]
    if case == "pending":
        entry["retrieved_on"] = "pending"
    elif case == "absent":
        entry["quoted"] = "a sentence not in the copy"
    elif case == "digest":
        entry["sha256"] = "0" * 64
    else:
        entry["sha256"] = env.p.fees.document_sha256
    path.write_text(json.dumps(doc))
    rc, out, _ = env.check()
    assert rc == 64 and match in out


def test_27_schema_7_refuses_a_source_that_is_not_registered(tmp_path, monkeypatch, capsys):
    from tests.support.fetch_env import _passing_fetch_env
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src.name = "othervendor"
    assert trada_fetch.main("bars", source_obj=src) == 64
    assert "is not the registered source 'eodhd'" in capsys.readouterr().out


def test_27_an_evidence_source_that_is_not_the_generation_source_is_refused(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    second = json.loads(Path(env.research / "field-evidence.json").read_text())["second_source"]
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second,
                                                                  source="tiingo")))
    rc, out, _ = env.check()
    assert rc == 64 and "is not the source of the generation and the adapter 'eodhd'" in out


def test_39_a_generation_whose_plan_differs_from_the_adapter_is_refused(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    env.src.plan = "another plan"
    rc, out, _ = env.check()
    assert rc == 64 and "its source or plan differs from the adapter 'eodhd'" in out


def test_39_an_adapter_with_no_vendor_hosts_is_refused(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    import trada_fetch.source as source
    monkeypatch.setitem(source.ADAPTER_HOSTS, "eodhd", ())
    rc, out, _ = env.check()
    assert rc == 64 and "has no vendor host list" in out


def test_28_the_adapter_names_the_source_and_the_plan_everywhere(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    out = accept(env)
    snap = env.research / "snapshots" / "vintage-1"
    manifest = json.loads((snap / "manifest.json").read_text())
    report = env.report()
    gen = json.loads(next((env.cache / "v1" / "eodhd" / "generations").glob("g*/manifest.json")).read_text())
    for doc in (manifest, report, gen):
        assert (doc["source"], doc["plan"]) == ("eodhd", "EOD Historical Data: All World")
    assert 'source = "eodhd"' in out and 'plan = "EOD Historical Data: All World"' in out
    assert "base-trend-002.vintages.toml" in out
    assert report["second_source_hosts"] == ["kibot.com"] and report["vendor_hosts"] == ["eodhd.com"]
    text = json.dumps([manifest, report, gen]) + out
    assert "named_by_the_accepted_vintage" not in text
    assert "EODHD field definitions" in json.dumps(report["source_facts"])


def test_29_a_kibot_file_with_0_matching_rows_gives_2_findings_for_each_bar(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch, fetch=False)
    # 2 rows on Saturdays: the file is verified but matches no vendor session.
    rows = [(date(2007, 1, 13), D("1"), D("1"), D("1"), D("1"), D(1)),
            (date(2011, 1, 29), D("1"), D("1"), D("1"), D("1"), D(1))]
    raw = kibot_bytes(rows)
    url = ("https://api.kibot.com/?action=history&symbol=SHV&interval=daily"
           "&startdate=2005-01-03&enddate=2011-02-01&unadjusted=1")
    second = write_kibot(env.research, env.src, env.p, raw_override={"SHV": raw},
                         receipt_override={"SHV": receipt_for("SHV", raw, rows, url=url)})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    capture(trada_fetch.main, "bars", source_obj=env.src)
    shv_bars = len(env.src.fetch_bars("SHV", env.p.history_start, date(2011, 2, 1)))
    missing = env.findings(reason="missing_kibot_bar", symbol="SHV")
    assert len(missing) == 2 * shv_bars
    assert env.check()[0] == 64


def test_29_a_missing_kibot_file_is_an_input_error(tmp_path, monkeypatch):
    env = passing_env(tmp_path, monkeypatch)
    (env.research / "acceptance" / "second-source" / "TLT.csv").unlink()
    rc, out, _ = env.check()
    assert rc == 64 and "second source TLT: the file is missing or unreadable" in out
    assert "missing_kibot_bar" not in out


@pytest.mark.parametrize("kibot_row", [True, False])
def test_30_a_missing_vendor_bar_fails_check_1(tmp_path, monkeypatch, kibot_row):
    changes = {}
    env = passing_env(tmp_path, monkeypatch, fetch=False)
    env.src.changes = changes
    original = env.src.fetch_bars

    def without_day(symbol, start, end):
        return tuple(b for b in original(symbol, start, end) if not (symbol == "IYR" and b.day == DAY))
    env.src.fetch_bars = without_day
    if not kibot_row:
        second = write_kibot(env.research, env.src, env.p)
        monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    capture(trada_fetch.main, "bars", source_obj=env.src)
    rc, out, _ = env.check()
    assert rc == 64
    assert f"IYR {DAY} check 1 " in out
    assert "check 12" not in out  # check 12 starts from the vendor bars


@pytest.mark.parametrize("case", ["no_second_source", "empty_files"])
def test_37_schema_8_with_no_second_source_input_refuses_check_and_snapshot(tmp_path, monkeypatch, case):
    env = passing_env(tmp_path, monkeypatch)
    path = env.research / "field-evidence.json"
    doc = json.loads(path.read_text())
    if case == "no_second_source":
        del doc["second_source"]
    else:
        doc["second_source"]["files"] = {}
    path.write_text(json.dumps(doc))
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64 and "second source:" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()


def test_37_run_quality_checks_never_skips_check_12():
    from trada.data.quality import QualityThresholds, run_quality_checks
    history = History(calendar=CAL, start=DAY, bars={"SPY": (regular_bar(
        DAY, D(1), D(1), D(1), D(1), D(1), D(1)),)})
    th = QualityThresholds(D("0.2"), D("0.1"), 5, D("0.1"), D("10"), D("0.01"), D("0.01"), D("0.01"))
    with pytest.raises(ValueError, match="never skipped"):
        run_quality_checks(history, th, required_start=DAY, required_end=DAY,
                           gross_error_limit_bps=D("100"))


def test_38_the_report_counts_compared_and_missing_fields_for_each_symbol_and_year(tmp_path, monkeypatch):
    drop = date(2009, 3, 4)
    env = passing_env(tmp_path, monkeypatch, kibot_drop={"LQD": (drop,)})
    gaps = env.findings(reason="missing_kibot_bar", symbol="LQD")
    assert len(gaps) == 2
    for finding in gaps:
        confirm(env, finding)
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    counts = env.report()["second_source_check"]["counts"]
    assert sorted(counts["SHV"]) == [str(y) for y in range(2007, 2012)]
    assert sorted(counts["SPY"]) == [str(y) for y in range(2005, 2012)]
    lqd = counts["LQD"]["2009"]
    regular = lqd["regular"]
    assert lqd["missing_kibot_bar"] == 2 and lqd["in_band"] == 2 * regular - 2
    assert lqd["price_gap"] == 0 and lqd["vendor_bar_without_price"] == 0
    shv_2007 = counts["SHV"]["2007"]
    first = date(2007, 1, 11)
    assert shv_2007["regular"] == len(CAL.sessions_between(first, date(2007, 12, 31)))


def test_a_stale_check_12_confirmation_stops_preview_and_snapshot(tmp_path, monkeypatch):
    """The reviewer's case: a confirmation made from final-row digests stays in the file
    next to the valid raw confirmation. Both commands refuse and write nothing."""
    from tests.support.bt002 import bar_digest, correct
    from tests.test_bt002_quotations import DAY, SYM, _gap_env
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    res = env.result()
    final = next(i for i in res["report"].issues if i.check == 12 and i.inputs["field"] == "open")
    confirm(env, final, replacement=bar_digest(res["history"].bar_on(SYM, DAY)))
    confirm(env, found["open"])
    commit(env.repo, "entries")
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    before = ledger.read_text()
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert f"resolution {final.record_digest}: the committed check-12 confirmation is not applied" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    assert ledger.read_text() == before  # no receipt


def test_a_confirmation_whose_finding_disappeared_stops_preview(tmp_path, monkeypatch):
    """The SME case: the reference changes after the confirmation, so the finding is gone
    and the old entry is not applied."""
    from tests.test_bt002_quotations import DAY, SYM, _gap_env
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    confirm(env, finding)
    second = write_kibot(env.research, env.src, env.p)  # the refreshed reference agrees
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    assert env.findings(reason="price_gap") == []
    rc, out, _ = env.check()
    assert rc == 64
    assert "the committed check-12 confirmation is not applied" in out
