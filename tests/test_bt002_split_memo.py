"""Exchange split memos and the split ratio in prices (trada-0014).

The memo below is invented. It has the layout of an exchange series adjustment memo: a
numbered heading, the notice date, the fund with its symbol in brackets, the split line,
a record-date sentence, a wrapped ex-date sentence and an options sentence. The prices are
the synthetic prices of the five-split fixture. No test uses the network or real data.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from trada.data import quality
from trada.data.bars import Bar, History
from trada.data.events import Split
from trada.data.quality import entry_digest
from trada.prereg import load_resolutions
from tests.support.backtest import calendar
from tests.support.bt002 import Bt2Source, accept, commit, correct, guard
from tests.test_bt002_review2 import (EX_2005, EX_2008, NOTICES, SPLITS, _entry, _FiveSplitsSource,
                                      _five_env, _supplies)

HEADING = "SERIES ADJUSTMENT 4410-77\n"
QUOTED = "July 21, 2008\n\nExample Emerging Markets Fund (EEM)\n3 for 1 Stock Split"
EFFECTIVE = "Ex-distribution date for\nthe stock split will be Thursday, July 24, 2008."
RECORD = ("Example Emerging Markets Fund (EEM) declared a 3 for 1 stock split for holders of "
          "record on Monday,\nJuly 21, 2008.")
OPTIONS = ("From the opening on Thursday, July 24, 2008, trading in EEM option series will be on an\n"
           "          adjusted basis.")
MEMO = (HEADING + QUOTED + "\n"
        "Ex-Distribution Date: 7/24/2008\n"
        "\n"
        "The exchange gives notice of the share split below.\n"
        + RECORD + "\n"
        + EFFECTIVE + "\n"
        "\n"
        "Options\n"
        + OPTIONS + "\n")
NOTICE_DATE = date(2008, 7, 21)
RESOLUTIONS = "base-trend-002.resolutions.toml"
RATIO_LINE = ("the open of the ex-date and the close of the session before differ from the split "
              "factor by more than the registered return_flag")
NO_PRICE_LINE = ("the split ratio check has no regular session before the ex-date, or no positive "
                 "open on the ex-date, or no positive close on the session before")
SEVERAL_LINE = "the symbol has several splits on this date; the owner must reconcile them"
HEADING_ERROR = "the saved copy is a SERIES ADJUSTMENT memo and the recorded heading is not its numbered heading"
BYTES_ERROR = "the memo heading and the quotation are not the first bytes of the saved copy"
ASCII_ERROR = "the memo quotation holds a non-ASCII character"
DATE_ERROR = "the memo quotation does not start with 1 complete notice date"
SUBJECT_ERROR = "the memo subject does not name the split of the flagged fund and no other fund"
OTHER_DATE_ERROR = "the memo quotation states a year or a numeric date after its notice date"
EFFECTIVE_ERROR = "the effective passage does not name the start of split-adjusted trading"
ABSENT_ERROR = "the quoted first split-adjusted trading date is absent from the saved copy"


def _memo(monkeypatch, *, copy=MEMO, heading=HEADING, quoted=QUOTED, effective=EFFECTIVE,
          announced=NOTICE_DATE):
    monkeypatch.setitem(NOTICES, "memo", dict(copy=copy, heading=heading, quoted=quoted,
                                              announced_on=announced, effective=effective))


def _crlf(text: str) -> str:
    return text.replace("\n", "\r\n")


def _runs(env):
    """Preview and snapshot outputs. A refused snapshot writes no vintage."""
    out = []
    for run in (env.check, env.snapshot):
        rc, text, _ = run()
        out.append((rc, text))
    return out


def _refused(env, match):
    for rc, out in _runs(env):
        assert rc == 64, out
        assert match in out, out
    assert not (env.research / "snapshots" / "vintage-1").exists()


def _both(env, expected):
    """Preview and snapshot return ``expected``. A refusal writes no vintage; a pass
    writes vintage 1. Return the 2 outputs."""
    outs = []
    for rc, out in _runs(env):
        assert rc == expected, out
        outs.append(out)
    assert (env.research / "snapshots" / "vintage-1").exists() is (expected == 0)
    return outs


def _guard_without_kibot(env):
    """The guard result with the Kibot files moved away, and the result with them."""
    with_files = guard(env)
    folder = env.research / "acceptance" / "second-source"
    hidden = env.research / "second-source-hidden"
    shutil.move(folder, hidden)
    try:
        without = guard(env)
    finally:
        shutil.move(hidden, folder)
    assert (without.ok, without.errors) == (with_files.ok, with_files.errors)
    return with_files


# --- T1 to T6: the memo passes and the 3 controls are refused -------------------------------

def test_t1_the_memo_clears_the_2008_split(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    stored = {(s["symbol"], s["ex_date"]): s["announced_on"] for s in env.report()["supplies"]}
    assert stored[("EEM", "2008-07-24")] == "2008-07-21"
    result = _guard_without_kibot(env)
    assert result.ok, result.errors


def _refused_everywhere(tmp_path, monkeypatch, match, **memo):
    """Preview and snapshot refuse the memo variant. The guard refuses it after a vintage
    was accepted with the memo of T1 (T6, T21)."""
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    path = env.prereg_dir / RESOLUTIONS
    frozen = path.read_text()
    _memo(monkeypatch)
    right = _supplies(env, issues, splits, eem_2008="memo")
    _memo(monkeypatch, **memo)
    wrong = _supplies(env, issues, splits, eem_2008="memo")
    path.write_text(frozen + wrong)
    commit(env.repo, "variant")
    _refused(env, match)
    path.write_text(frozen + right)
    commit(env.repo, "memo")
    accept(env)
    assert guard(env).ok
    path.write_text(frozen + wrong)
    commit(env.repo, "variant after acceptance")
    assert not guard(env).ok


_CHANGED_2009 = EFFECTIVE.replace("Thursday, July 24, 2008.", "Friday, July 24, 2009.")


@pytest.mark.parametrize("memo,match", [
    (dict(effective=RECORD), EFFECTIVE_ERROR),                                    # T2
    (dict(effective=OPTIONS), EFFECTIVE_ERROR),                                   # T3
    (dict(effective=_CHANGED_2009), ABSENT_ERROR),                                # T4
    (dict(effective=_CHANGED_2009, copy=MEMO.replace(EFFECTIVE, _CHANGED_2009)),  # T5
     "the notice gives the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
], ids=["t2-record", "t3-options", "t4-2009-absent", "t5-2009-in-copy"])
def test_t2_to_t6_the_controls_are_refused(tmp_path, monkeypatch, memo, match):
    _refused_everywhere(tmp_path, monkeypatch, match, **memo)


# --- T7 to T11: rule E2 ---------------------------------------------------------------------

@pytest.mark.parametrize("sentence", [
    "The ex-date for the stock split is not July 24, 2008.",                      # T7
    "After the split, the cash distribution ex-date is July 24, 2008.",          # T8
    "The split ex-date is pending. The meeting is July 24, 2008.",               # T9
    "Distribution date for the stock split will be Thursday, July 24, 2008.",
    "Ex-dividend date for the stock split will be Thursday, July 24, 2008.",
    "The Ex-date for the split is July 24, 2008.",
    "Ex-date for the split is July 24, 2008. ",
])
def test_t7_to_t10_other_sentences_are_refused(tmp_path, monkeypatch, sentence):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch, copy=MEMO.replace(EFFECTIVE, sentence + "\n"), effective=sentence)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "variant")
    _refused(env, EFFECTIVE_ERROR)


@pytest.mark.parametrize("sentence", [
    "Ex-date for the split is July 24, 2008.",
    "EX-DATE for the stock split will be 24 July 2008.",
    EFFECTIVE,
])
def test_t10_the_ex_date_sentence_forms_pass(tmp_path, monkeypatch, sentence):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch, copy=MEMO.replace(EFFECTIVE, sentence), effective=sentence)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "variant")
    _both(env, 0)


@pytest.mark.parametrize("sentence,ok", [
    ("Ex-date for the split is July 24, 2008.", True),
    ("ex-distribution date for the split is July 24, 2008.", True),
    ("Ex-Distribution\nDate for the stock split will be Thursday, July 24, 2008.", True),
    ("EX-DATE for the stock split will be 24 July 2008.", True),
    ("Ex-date For the split is July 24, 2008.", False),
    ("Ex-date for the split is not July 24, 2008.", False),
    ("Ex-date for the split is July 24, 2008", False),
    ("Ex-date for the split is July 24, 2008. ", False),
    (" Ex-date for the split is July 24, 2008.", False),
    ("Ex-date for the split is Thursday July 24, 2008.", False),
    ("Ex-date for the split is July 24, 2008 and July 25, 2008.", False),
    ("Ex-date for the\n\nsplit is July 24, 2008.", False),
])
def test_t10_the_ex_date_sentence_is_matched_whole(sentence, ok):
    assert (quality._EX_DATE_SENTENCE.fullmatch(sentence) is not None) is ok


def test_t11_a_space_for_the_line_break_is_absent_from_the_copy(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch, effective=EFFECTIVE.replace("\n", " "))
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "variant")
    _refused(env, ABSENT_ERROR)


# --- T12 to T21: rule H2 --------------------------------------------------------------------

_LINES_1_TO_5 = HEADING + QUOTED
_SPLIT_NOTICE_COPY = MEMO.replace(HEADING, HEADING + "Split notice\n", 1)
_DATE_HEADING = "SERIES ADJUSTMENT 2008-07-21\n"
_TWO_FUNDS = "July 21, 2008\nReference (EEM)\nFund (EFA) Stock Split"
_EFA = QUOTED.replace("(EEM)", "(EFA)")
_SECOND_SYMBOL = QUOTED.replace("3 for 1", "EFA 3 for 1")
_CUT_LINE = MEMO.replace("3 for 1 Stock Split\n", "3 for 1 Stock Split for (EFA)\n", 1)
_LINE_6 = QUOTED + "\nEx-Distribution Date: 7/24/2008"


@pytest.mark.parametrize("memo,match", [
    (dict(heading=_LINES_1_TO_5, quoted="\n"), HEADING_ERROR),                             # T12
    (dict(copy=_SPLIT_NOTICE_COPY, heading=HEADING + "Split notice\n"), HEADING_ERROR),    # T13
    (dict(copy="﻿" + _SPLIT_NOTICE_COPY, heading=HEADING + "Split notice\n"), HEADING_ERROR),
    (dict(copy=_DATE_HEADING + "Fund (EEM)\nStock Split\n" + MEMO[len(_LINES_1_TO_5) + 1:],
          heading=_DATE_HEADING, quoted="Fund (EEM)\nStock Split"), DATE_ERROR),         # T14
    (dict(copy=MEMO.replace(QUOTED, _TWO_FUNDS), quoted=_TWO_FUNDS), SUBJECT_ERROR),       # T15
    (dict(copy=MEMO.replace(QUOTED, _EFA), quoted=_EFA), SUBJECT_ERROR),                   # T16
    (dict(copy=MEMO.replace(QUOTED, _SECOND_SYMBOL), quoted=_SECOND_SYMBOL), SUBJECT_ERROR),
    (dict(quoted="July 21, 2008"), SUBJECT_ERROR),
    (dict(copy=_CUT_LINE), SUBJECT_ERROR),
    (dict(heading=_crlf(HEADING), quoted=_crlf(QUOTED)), BYTES_ERROR),                     # T17
    (dict(copy=_crlf(MEMO), effective=_crlf(EFFECTIVE)), BYTES_ERROR),
    (dict(copy="﻿" + MEMO), BYTES_ERROR),
    (dict(copy="\n" + MEMO), BYTES_ERROR),                                                 # T19
    (dict(copy=MEMO.replace(HEADING, "SERIES ADJUSTMENT\n", 1), heading="SERIES ADJUSTMENT\n"),
     HEADING_ERROR),
    (dict(copy=MEMO.replace(HEADING, HEADING.lower(), 1), heading=HEADING.lower()), HEADING_ERROR),
    (dict(quoted=_LINE_6), OTHER_DATE_ERROR),                                              # T20
], ids=["t12-lines-1-to-5", "t13-notice-word", "t13-byte-order-mark", "t14-date-heading",
        "t15-two-funds", "t16-other-fund", "t16-second-symbol", "t16-date-only", "t16-cut-split-line",
        "t17-crlf-quote", "t17-crlf-copy", "t17-byte-order-mark", "t19-empty-line", "t19-no-number",
        "t19-lower-case", "t20-line-6"])
def test_t12_to_t21_memo_refusals(tmp_path, monkeypatch, memo, match):
    _refused_everywhere(tmp_path, monkeypatch, match, **memo)


def test_t18_a_crlf_memo_with_crlf_quotations_passes(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch, copy=_crlf(MEMO), heading=_crlf(HEADING), quoted=_crlf(QUOTED),
          effective=_crlf(EFFECTIVE))
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("text,memo", [
    (MEMO, True), ("﻿" + MEMO, True), ("\n \t" + MEMO, True), (MEMO.lower(), True),
    ("Example Funds Announce Share Splits\n" + MEMO, False),
])
def test_memo_detection_skips_a_byte_order_mark_and_white_space(text, memo):
    assert quality.is_memo_copy(text) is memo


# --- H1 and the saved-copy reader (SME follow-up 4) -----------------------------------------

def _crlf_release(monkeypatch, heading):
    n = dict(NOTICES["release_2005"])
    monkeypatch.setitem(NOTICES, "release_2005", dict(n, copy=_crlf(n["copy"]), heading=heading))


def test_h1_a_crlf_copy_with_a_crlf_passage_passes(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _crlf_release(monkeypatch, _crlf(NOTICES["release_2005"]["heading"]))
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out


def test_h1_a_crlf_copy_with_an_lf_passage_is_refused(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _crlf_release(monkeypatch, NOTICES["release_2005"]["heading"])
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    _refused(env, "the recorded heading is not directly before the quotation in the saved copy")


def test_a_date_only_memo_dated_on_the_session_before_is_refused_by_check_11(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    quoted = QUOTED.replace("July 21, 2008", "July 23, 2008")
    _memo(monkeypatch, copy=MEMO.replace(QUOTED, quoted), quoted=quoted, announced=date(2008, 7, 23))
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "supplies")
    for rc, out in _runs(env):
        assert rc == 64, out
        # The memo supply is verified: the only refusal is the check-11 issue.
        refusals = [line for line in out.splitlines() if line.startswith("refused: ")]
        assert refusals == ["refused: acceptance: 1 unresolved visible issue(s)"], out
        assert "  EEM 2008-07-24 check 11 record" in out
        assert "check 13" not in out


# --- check 13 in the five-split fixture -----------------------------------------------------

class _StepSource(_FiveSplitsSource):
    """The five splits with the open of chosen ex-dates set to ``close[d] / F x m``. The
    closes do not change. The high or the low of the ex-date holds the new open."""

    def __init__(self, prereg, *, steps):
        super().__init__(prereg)
        self.steps = steps

    def fetch_bars(self, symbol, start, end):
        bars = list(super().fetch_bars(symbol, start, end))
        for k, bar in enumerate(bars):
            m = self.steps.get((symbol, bar.day))
            if m is None:
                continue
            factor = SPLITS[(symbol, bar.day)]
            new = bars[k - 1].close / factor * m
            assert new * factor == bars[k - 1].close * m  # exact, no rounding
            bars[k] = replace(bar, open=new, high=max(bar.high, new), low=min(bar.low, new))
        return tuple(bars)


def _check13(symbol, day):
    return [(13, symbol, day)]


def _step_env(tmp_path, monkeypatch, steps, *, others=(), **kw):
    return _five_env(tmp_path, monkeypatch, source=lambda p: _StepSource(p, steps=steps),
                     others=others, **kw)


def _entry_of(env, issue):
    entries = load_resolutions(env.prereg_dir / RESOLUTIONS, registration_schema=env.p.schema).entries
    res, = (e for e in entries if e.record_digest == issue.record_digest)
    return res


def _supply_line(env, issue):
    res = _entry_of(env, issue)
    copy = res.independent_source.rsplit("sha256:", 1)[1]
    return (f"resolution {issue.record_digest} in {RESOLUTIONS}, entry_digest {entry_digest(res)}, "
            f"copy_sha256 {copy}")


@pytest.mark.parametrize("notice", ["memo", "supplement_2008"])
def test_t22_t23_a_wrong_ratio_with_a_supply(tmp_path, monkeypatch, notice):
    steps = {("EEM", EX_2008): D("1.5")}
    env, issues, splits = _step_env(tmp_path, monkeypatch, steps, others=_check13("EEM", EX_2008))
    _memo(monkeypatch)
    env.append(_supplies(env, issues, splits, eem_2008=notice))
    commit(env.repo, "supplies")
    split_line = f"split EEM 2008-07-24: {RATIO_LINE}"
    supply_line = _supply_line(env, issues["EEM", EX_2008])
    for rc, out in _runs(env):
        assert rc == 64, out
        assert f"refused: {split_line}\nrefused: {supply_line}\n" in out
        assert "refused: acceptance: 1 unresolved visible issue(s)" in out
        assert "  EEM 2008-07-24 check 13 record" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    # T23: a snapshot made with check 13 patched out; the real guard refuses it.
    with monkeypatch.context() as m:
        m.setattr(quality, "check_split_ratio", lambda *a, **k: [])
        accept(env)
    result = _guard_without_kibot(env)
    assert not result.ok
    assert list(result.errors) == [split_line, supply_line]


class _VendorNoticeSource(_StepSource):
    """The EEM 2008 split comes with a vendor notice date."""

    def fetch_events(self, symbol, start, end):
        divs, splits = super().fetch_events(symbol, start, end)
        return divs, tuple(replace(s, announced_on=date(2008, 7, 11), evidence_kind="date_only")
                           if (s.symbol, s.ex_date) == ("EEM", EX_2008) else s for s in splits)


def test_t24_a_wrong_ratio_with_a_vendor_notice_gives_only_the_split_line(tmp_path, monkeypatch):
    steps = {("EEM", EX_2008): D("1.5")}
    keys = set(SPLITS) - {("EEM", EX_2008)}
    env, issues, splits = _five_env(tmp_path, monkeypatch,
                                    source=lambda p: _VendorNoticeSource(p, steps=steps),
                                    notices=keys, others=_check13("EEM", EX_2008))
    env.append("".join(_entry(env, issues[k], splits[k], "release_2005") for k in sorted(keys)))
    commit(env.repo, "supplies")
    split_line = f"split EEM 2008-07-24: {RATIO_LINE}"
    for rc, out in _runs(env):
        assert rc == 64, out
        assert f"refused: {split_line}\nrefused: acceptance: 1 unresolved visible issue(s)\n" in out
        assert "refused: resolution" not in out
    with monkeypatch.context() as m:
        m.setattr(quality, "check_split_ratio", lambda *a, **k: [])
        accept(env)
    result = _guard_without_kibot(env)
    assert list(result.errors) == [split_line]


def test_t25_the_supply_line_names_the_entry_of_the_fund(tmp_path, monkeypatch):
    steps = {("EFA", EX_2005): D("1.5")}
    env, issues, splits = _step_env(tmp_path, monkeypatch, steps, others=_check13("EFA", EX_2005))
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    efa = _supply_line(env, issues["EFA", EX_2005])
    for out in _both(env, 64):
        assert f"refused: split EFA 2005-06-09: {RATIO_LINE}\nrefused: {efa}\n" in out
        for other in ("EEM", "IJR"):
            assert entry_digest(_entry_of(env, issues[other, EX_2005])) not in out
    # The 3 funds share 1 completed row and 1 replacement digest.
    assert len({_entry_of(env, issues[s, EX_2005]).replacement_digest for s in ("EEM", "IJR", "EFA")}) == 1


@pytest.mark.parametrize("m,passes", [(D("0.8"), True), (D("1.2"), True),
                                      (D("0.7999"), False), (D("1.2001"), False)])
def test_t26_the_border_of_the_return_flag(tmp_path, monkeypatch, m, passes):
    steps = {("IYR", EX_2005): m}
    env, issues, splits = _step_env(tmp_path, monkeypatch, steps,
                                    others=() if passes else _check13("IYR", EX_2005))
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    outs = _both(env, 0 if passes else 64)
    for out in outs if not passes else ():
        assert f"refused: split IYR 2005-06-09: {RATIO_LINE}\nrefused: {_supply_line(env, issues['IYR', EX_2005])}\n" in out
        assert "refused: acceptance: 1 unresolved visible issue(s)" in out


def _no_trade(bar):
    return replace(bar, bar_class="no_trade", open=None, high=None, low=None, close=None,
                   volume=D(0), vendor_adj_close=None)


class _NoTradeSource(_FiveSplitsSource):
    def fetch_bars(self, symbol, start, end):
        return tuple(_no_trade(b) if (symbol, b.day) == ("EEM", EX_2008) else b
                     for b in super().fetch_bars(symbol, start, end))


def test_t27_no_price_with_a_supply_gives_the_supply_line(tmp_path, monkeypatch):
    """A no-trade ex-date also trips checks 3, 6, 7 and 12. Check 13 adds its own line."""
    others = [(3, "EEM", date(2008, 7, 25)), (6, "EEM", EX_2008), (7, "EEM", date(2008, 12, 31)),
              (7, "EEM", date(2011, 2, 1)), (12, "EEM", EX_2008), (13, "EEM", EX_2008)]
    env, issues, splits = _five_env(tmp_path, monkeypatch, source=_NoTradeSource, others=others)
    _memo(monkeypatch)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "supplies")
    supply_line = _supply_line(env, issues["EEM", EX_2008])
    for rc, out in _runs(env):
        assert rc == 64, out
        assert f"refused: split EEM 2008-07-24: {NO_PRICE_LINE}\nrefused: {supply_line}\n" in out


class _TwoSplitsSource(_FiveSplitsSource):
    def fetch_events(self, symbol, start, end):
        divs, splits = super().fetch_events(symbol, start, end)
        if symbol == "EEM":
            splits += (Split("EEM", EX_2008, D(2), D(1)),)
        return divs, splits


def test_t28_several_splits_on_one_date(tmp_path, monkeypatch):
    """The second split also trips checks 3, 6 and 7. Check 13 refuses each split row."""
    others = [(3, "EEM", EX_2008), (6, "EEM", EX_2008), (7, "EEM", date(2008, 12, 31)),
              (7, "EEM", date(2011, 2, 1)), (13, "EEM", EX_2008), (13, "EEM", EX_2008)]
    env, _issues, _splits = _five_env(tmp_path, monkeypatch, source=_TwoSplitsSource, others=others)
    for out in _both(env, 64):
        assert out.count(f"refused: split EEM 2008-07-24: {SEVERAL_LINE}\n") == 2
        assert out.count("  EEM 2008-07-24 check 13 record") == 2


class _OpenSource(_FiveSplitsSource):
    """The EEM open of 2008-07-24 is ``close[d] / 3 x 1.5`` when ``wrong`` is true. The
    high and the low hold this open and the cent of the delivered open."""

    def __init__(self, prereg, *, wrong):
        super().__init__(prereg)
        self.wrong = wrong

    def fetch_bars(self, symbol, start, end):
        bars = list(super().fetch_bars(symbol, start, end))
        for k, bar in enumerate(bars):
            if (symbol, bar.day) != ("EEM", EX_2008):
                continue
            step = bars[k - 1].close / 3 * D("1.5")
            prices = (step, bar.open.quantize(D("0.01")), step.quantize(D("0.01")))
            bars[k] = replace(bar, open=step if self.wrong else bar.open,
                              high=max(bar.high, *prices), low=min(bar.low, *prices))
        return tuple(bars)


@pytest.mark.parametrize("wrong", [True, False], ids=["correction-passes", "correction-refuses"])
def test_a_verified_open_correction_moves_check_13_across_the_limit(tmp_path, monkeypatch, wrong):
    """The vendor open and the Kibot open differ. A verified correction sets the open to
    the Kibot cent. Check 13 judges the final rows."""
    from tests.support.bt002 import write_evidence, write_kibot
    env, issues, splits = _five_env(tmp_path, monkeypatch, source=lambda p: _OpenSource(p, wrong=wrong),
                                    others=_check13("EEM", EX_2008) if wrong else ())
    delivered = env.result()["delivered"]
    bar = delivered.bar_on("EEM", EX_2008)
    step = (delivered.bar_on("EEM", date(2008, 7, 23)).close / 3 * D("1.5")).quantize(D("0.01"))
    plain, = (b for b in _FiveSplitsSource(env.p).fetch_bars("EEM", EX_2008, EX_2008) if b.day == EX_2008)
    target = plain.open.quantize(D("0.01")) if wrong else step
    second = write_kibot(env.research, env.src, env.p, changes={"EEM": {EX_2008: (target, bar.close)}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    finding, = env.findings(reason="price_gap", symbol="EEM", field="open")
    _memo(monkeypatch)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    correct(env, finding.record_digest, "EEM", EX_2008, "open", str(target))
    commit(env.repo, "supplies and correction")
    res = env.result()
    raw = [i.check for i in res["raw_report"].issues if i.check == 13]
    final = [i.check for i in res["report"].issues if i.check == 13]
    assert (raw, final) == (([13], []) if wrong else ([], [13]))
    outs = _both(env, 0 if wrong else 64)
    supply_line = _supply_line(env, issues["EEM", EX_2008])
    for out in outs if not wrong else ():
        assert f"refused: split EEM 2008-07-24: {RATIO_LINE}\nrefused: {supply_line}\n" in out


# --- check 13 as a function: the inputs an earlier check stops ------------------------------

CAL = calendar()
TH = D("0.20")


def _history(bars, splits, symbol="EEM"):
    return History(calendar=CAL, start=CAL.start, bars={symbol: tuple(bars)},
                   splits={symbol: tuple(splits)})


def _regular(day, *, open_=D(40), close=D(100)):
    return Bar(day, "regular", open_, D(200), D(1), close, D(1000), close)


E = date(2008, 7, 24)
DAY_D = date(2008, 7, 23)
SPLIT_3 = Split("EEM", E, D(3), D(1))


@pytest.mark.parametrize("open_,issue", [(D(40), False), (D("33.34"), False),
                                         (D("40.004"), True), (D("26.66"), True)])
def test_check_13_at_the_border(open_, issue):
    history = _history([_regular(DAY_D), _regular(E, open_=open_)], [SPLIT_3])
    found = quality.check_split_ratio(history, "EEM", TH, cutoff=E)
    assert [(i.check, i.detail) for i in found] == ([(13, quality.SPLIT_RATIO)] if issue else [])


@pytest.mark.parametrize("bars,split", [
    ([_regular(DAY_D), Bar(E, "no_trade")], SPLIT_3),
    ([_regular(DAY_D), Bar(E, "no_eligible_price", volume=D(5))], SPLIT_3),
    ([Bar(DAY_D, "regular", D(1), D(1), D(1), None), _regular(E)], SPLIT_3),
    ([_regular(DAY_D), _regular(E, open_=D(0))], SPLIT_3),
    ([_regular(DAY_D), _regular(E, open_=D(-40))], SPLIT_3),
    ([_regular(DAY_D, close=D("NaN")), _regular(E)], SPLIT_3),
    ([_regular(DAY_D), _regular(E, open_=D("Infinity"))], SPLIT_3),
    ([_regular(E)], SPLIT_3),
    ([_regular(DAY_D)], SPLIT_3),
    ([_regular(CAL.start)], Split("EEM", CAL.start, D(3), D(1))),
    ([_regular(DAY_D), _regular(E)], Split("EEM", date(2008, 7, 26), D(3), D(1))),
], ids=["no-trade", "no-eligible-price", "no-close", "zero-open", "negative-open", "nan-close",
        "infinite-open", "no-bar-d", "no-bar-e", "first-session", "not-a-session"])
def test_t27_no_price_inputs(bars, split):
    found = quality.check_split_ratio(_history(bars, [split]), "EEM", TH, cutoff=date(2011, 2, 1))
    assert [(i.check, i.day, i.detail) for i in found] == [(13, split.ex_date, quality.SPLIT_NO_PRICE)]


def test_t28_several_splits_skip_the_price_lookup():
    history = _history([], [SPLIT_3, Split("EEM", E, D(2), D(1))])
    found = quality.check_split_ratio(history, "EEM", TH, cutoff=E)
    assert [(i.detail, i.inputs["event"]["split_new"]) for i in found] == [
        (quality.SPLIT_SEVERAL, "3"), (quality.SPLIT_SEVERAL, "2")]


class _NoLookup(History):
    def bar_on(self, symbol, day):
        raise AssertionError("check 13 looked up a bar")


def test_t29_a_split_after_the_cutoff_is_skipped_before_any_lookup():
    history = _NoLookup(calendar=CAL, start=CAL.start, bars={"EEM": ()}, splits={"EEM": (SPLIT_3,)})
    assert quality.check_split_ratio(history, "EEM", TH, cutoff=DAY_D) == []


# --- PR #14 review round 1 ----------------------------------------------------------------

def _changing_copy(monkeypatch, sha, changed: bytes):
    """After the verified notice read of the saved copy ``sha``, its file holds ``changed``."""
    original = quality.read_saved_copy

    def read(acceptance_dir, copy_sha):
        copy = original(acceptance_dir, copy_sha)
        if copy_sha == sha:
            (Path(acceptance_dir) / f"{copy_sha}.txt").write_bytes(changed)
        return copy
    monkeypatch.setattr(quality, "read_saved_copy", read)


def _memo_sha():
    from tests.support.bt002 import sha
    return sha(MEMO.encode())


@pytest.mark.parametrize("variant,expected", [
    (dict(heading=_LINES_1_TO_5, quoted="\n"), 64),
    ({}, 0),
], ids=["shifted-heading", "section-2"])
def test_each_notice_check_uses_the_one_verified_read_of_the_copy(tmp_path, monkeypatch, variant, expected):
    """A copy that changes after the verified notice read cannot give the heading or the effective
    date. Before the fix, a shifted heading passed as H1 on the changed copy."""
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _memo(monkeypatch, **variant)
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "supplies")
    path = env.research / "acceptance" / f"{_memo_sha()}.txt"
    for run in (env.check, env.snapshot):
        with monkeypatch.context() as m:
            _changing_copy(m, _memo_sha(), b"Exchange notice\n" + MEMO.encode())
            rc, out, _ = run()
        path.write_bytes(MEMO.encode())
        assert rc == expected, out
        if expected:
            assert HEADING_ERROR in out
    assert (env.research / "snapshots" / "vintage-1").exists() is (expected == 0)


def test_a_changed_copy_is_refused_by_its_hash(tmp_path):
    (tmp_path / f"{_memo_sha()}.txt").write_bytes(b"\n" + MEMO.encode())
    with pytest.raises(quality.CorrectionError, match="digest differs"):
        quality.read_saved_copy(tmp_path, _memo_sha())


class _RatioSource(_FiveSplitsSource):
    """The IYR split of 2005-06-09 has the ratio ``new`` for ``old``. IYR prices are the
    synthetic prices times ``new`` before the ex-date and times ``old`` from the ex-date,
    so each price is exact. The open of the ex-date is ``close[d] x old / new x m``."""

    def __init__(self, prereg, *, new, old, m):
        super().__init__(prereg)
        self.new, self.old, self.m = D(new), D(old), D(m)

    def fetch_bars(self, symbol, start, end):
        if symbol != "IYR":
            return super().fetch_bars(symbol, start, end)
        bars = []
        for bar in Bt2Source.fetch_bars(self, symbol, start, end):
            if bar.close is not None:
                k = self.new if bar.day < EX_2005 else self.old
                bar = replace(bar, open=bar.open * k, high=bar.high * k, low=bar.low * k,
                              close=bar.close * k, vendor_adj_close=bar.vendor_adj_close * self.old)
            if bar.day == EX_2005:
                new = bars[-1].close * self.old * self.m / self.new
                assert new * self.new == bars[-1].close * self.old * self.m  # exact
                bar = replace(bar, open=new, high=max(bar.high, new), low=min(bar.low, new))
            bars.append(bar)
        return tuple(bars)

    def fetch_events(self, symbol, start, end):
        divs, splits = super().fetch_events(symbol, start, end)
        return divs, tuple(replace(s, new=self.new, old=self.old) if s.symbol == "IYR" else s
                           for s in splits)


@pytest.mark.parametrize("new,old,m,expected", [
    ("1", "3", "0.8", 0), ("1", "3", "1.2", 0), ("4", "3", "0.8", 0), ("4", "3", "1.2", 0),
    ("1", "3", "0.7999", 64), ("4", "3", "1.2001", 64),
])
def test_check_13_passes_an_exact_border_for_any_ratio(tmp_path, monkeypatch, new, old, m, expected):
    env, issues, splits = _five_env(tmp_path, monkeypatch,
                                    source=lambda p: _RatioSource(p, new=new, old=old, m=m),
                                    others=_check13("IYR", EX_2005) if expected else ())
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    for out in _both(env, expected):
        assert (f"refused: split IYR 2005-06-09: {RATIO_LINE}" in out) is bool(expected)


@pytest.mark.parametrize("new,old,close,open_,refused", [
    (1, 3, "10", "23.99", True), (1, 3, "10", "24.00", False), (1, 3, "10", "24.01", False),
    (1, 3, "10", "35.99", False), (1, 3, "10", "36.00", False), (1, 3, "10", "36.01", True),
    (4, 3, "40", "24", False), (4, 3, "40", "23.99", True), (4, 3, "40", "36", False),
    (1, 7, "10", "56", False), (1, 7, "10", "55.99", True),
])
def test_check_13_compares_exact_products(new, old, close, open_, refused):
    split = Split("EEM", E, D(new), D(old))
    history = _history([_regular(DAY_D, close=D(close)), _regular(E, open_=D(open_))], [split])
    found = quality.check_split_ratio(history, "EEM", TH, cutoff=E)
    assert [i.detail for i in found] == ([quality.SPLIT_RATIO] if refused else [])


def test_a_quotation_that_is_not_utf_8_keeps_exit_64(tmp_path, monkeypatch):
    """An escaped unpaired surrogate in the private JSON file is refused as a quotation."""
    import json
    from tests import test_bt002_review2 as review2
    from tests.support.bt002 import sha

    def ascii_quotation_file(research, doc):
        raw = json.dumps(doc, sort_keys=True).encode("ascii")
        digest = sha(raw)
        (research / "acceptance" / f"{digest}.json").write_bytes(raw)
        return digest
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    monkeypatch.setattr(review2, "quotation_file", ascii_quotation_file)
    _memo(monkeypatch, quoted=QUOTED + "\ud800")
    env.append(_supplies(env, issues, splits, eem_2008="memo"))
    commit(env.repo, "malformed quotation")
    for out in _both(env, 64):
        assert BYTES_ERROR in out


def test_t24_a_stale_entry_is_not_named_as_the_supply(tmp_path, monkeypatch):
    """The vendor fills the notice date. The old entry for the missing date is refused,
    and the check-13 refusal does not name it in preview, snapshot or guard."""
    steps = {("EEM", EX_2008): D("1.5")}
    keys = set(SPLITS) - {("EEM", EX_2008)}
    env, issues, splits = _five_env(tmp_path, monkeypatch,
                                    source=lambda p: _VendorNoticeSource(p, steps=steps),
                                    notices=keys, others=_check13("EEM", EX_2008))
    path = env.prereg_dir / RESOLUTIONS
    frozen = path.read_text()
    current = "".join(_entry(env, issues[k], splits[k], "release_2005") for k in sorted(keys))
    from trada.data.cache import events_to_rows
    original = replace(splits["EEM", EX_2008], announced_on=None, evidence_kind=None)
    old_issue = quality._issue(11, "EEM", EX_2008, "split not known before the open of its ex-date",
                               is_flag=False, inputs={"event": events_to_rows((), (original,), ())[0]})
    stale = _entry(env, old_issue, original, "supplement_2008")
    path.write_text(frozen + current + stale)
    commit(env.repo, "stale entry")
    split_line = f"split EEM 2008-07-24: {RATIO_LINE}"
    stale_error = f"resolution {old_issue.record_digest}: no matching split-notice issue (check 11)"
    for out in _both(env, 64):
        assert f"refused: {stale_error}" in out
        assert f"refused: {split_line}\nrefused: acceptance: 1 unresolved visible issue(s)\n" in out
        assert f"{old_issue.record_digest} in {RESOLUTIONS}" not in out
    path.write_text(frozen + current)
    commit(env.repo, "current entries")
    with monkeypatch.context() as m:
        m.setattr(quality, "check_split_ratio", lambda *a, **k: [])
        accept(env)
    path.write_text(frozen + current + stale)
    commit(env.repo, "stale entry after acceptance")
    result = guard(env)
    assert list(result.errors) == [
        f"resolution {old_issue.record_digest}: supply_missing_fact was not applied at acceptance",
        split_line]


_REPEATED = QUOTED + " July 21, 2008"


def test_h2_refuses_a_second_date_token_in_the_quotation(tmp_path, monkeypatch):
    _refused_everywhere(tmp_path, monkeypatch, OTHER_DATE_ERROR,
                        copy=MEMO.replace(QUOTED, _REPEATED), quoted=_REPEATED)


_MONDAY = EFFECTIVE.replace("Thursday", "Monday")


def test_e2_refuses_a_weekday_that_is_not_the_weekday_of_the_date(tmp_path, monkeypatch):
    _refused_everywhere(tmp_path, monkeypatch,
                        "the effective passage names Monday, but 2008-07-24 is a Thursday",
                        copy=MEMO.replace(EFFECTIVE, _MONDAY), effective=_MONDAY)


def test_h2_refuses_a_weekday_before_the_notice_date(tmp_path, monkeypatch):
    quoted = "Monday, " + QUOTED
    _refused_everywhere(tmp_path, monkeypatch, DATE_ERROR,
                        copy=MEMO.replace(QUOTED, quoted), quoted=quoted)


def test_the_check_13_lines_need_an_event_row():
    issue = quality.QualityIssue(13, "EEM", E, quality.SPLIT_RATIO, False, "sha256:x", {"event": "row"})
    with pytest.raises(ValueError, match="has no event row"):
        quality.split_ratio_lines(issue, (), RESOLUTIONS)


_SME_RATIOS = ((1, 3), (4, 3), (1, 7), (2, 3), (1, 10), (5, 4), (3, 1), (2, 1), (3, 2))


def test_check_13_passes_each_case_of_the_sme_equality_grid():
    """The SME grid of PR #14 round 1: for each ratio new/old, close[d] = new x k / 2 and
    open[e] = old x k / 2 x m, with k from 1 to 100 and m 0.8 or 1.2. Each case is an
    exact deviation of 0.20, so check 13 refuses none of the 1800 cases. Each case is a
    valid history: a notice dated before d, a split-neutral close[e] = old x k / 2, equal
    adjusted references and a second source with the same open and close. So the whole
    report has 0 issues."""
    from tests.support.bt002 import PREREG
    from trada.prereg import load_registration
    th = load_registration(PREREG / "base-trend-002.toml").quality
    assert th.return_flag == D("0.20")
    failed = []
    cases = 0
    for new, old in _SME_RATIOS:
        for k in range(1, 101):
            for m in (D("0.8"), D("1.2")):
                close_d = D(new) * k / 2
                close_e = D(old) * k / 2
                open_e = close_e * m
                high, low = max(open_e, close_e), min(open_e, close_e)
                bars = (Bar(DAY_D, "regular", close_d, close_d, close_d, close_d, D(1000), close_e),
                        Bar(E, "regular", open_e, high, low, close_e, D(1000), close_e))
                split = Split("EEM", E, D(new), D(old), announced_on=date(2008, 7, 21),
                              evidence_kind="date_only")
                history = _history(bars, [split])
                second = {"EEM": {b.day: (b.open, b.close) for b in bars}}
                report = quality.run_quality_checks(
                    history, th, required_start=DAY_D, required_end=E, required_symbols=("EEM",),
                    notice_check=True, second_source=second, gross_error_limit_bps=D(100))
                cases += 1
                if report.issues or not report.field_definitions_ok:
                    failed.append((new, old, k, m, [(i.check, i.detail) for i in report.issues]))
    assert cases == 1800
    assert failed == []


# --- PR #14 review round 2 ----------------------------------------------------------------

@pytest.mark.parametrize("later", [" 7/21/2008", " 2008-07-21"], ids=["us-date", "iso-date"])
def test_h2_takes_the_notice_date_only_from_the_opening_token(tmp_path, monkeypatch, later):
    """An impossible opening date cannot borrow a valid date from the split line."""
    quoted = QUOTED.replace("July 21, 2008", "June 31, 2008") + later
    _refused_everywhere(tmp_path, monkeypatch, DATE_ERROR,
                        copy=MEMO.replace(QUOTED, quoted), quoted=quoted)


@pytest.mark.parametrize("later", [" 21 July 2008", " 07.21.2008", " July 21st, 2008"],
                         ids=["day-month-year", "dotted-date", "ordinal-date"])
def test_h2_refuses_a_year_or_a_numeric_date_after_the_notice_date(tmp_path, monkeypatch, later):
    """H2 fails closed: after the opening notice date, the quotation states no year 19xx
    or 20xx and no digit groups joined by "/", "-" or "."."""
    quoted = QUOTED + later
    _refused_everywhere(tmp_path, monkeypatch, OTHER_DATE_ERROR,
                        copy=MEMO.replace(QUOTED, quoted), quoted=quoted)


@pytest.mark.parametrize("text,refused", [
    ("\n\nExample Emerging Markets Fund (EEM)\n3 for 1 Stock Split", False),
    ("\n\nFund 2008 (EEM)\n3 for 1 Stock Split", True),
    ("\n\nFund (EEM)\n3 for 1 Stock Split 7/21", True),
    ("\n\nFund (EEM)\n3 for 1 Stock Split 2008-07", True),
    ("\n\nFund (EEM)\n3 for 1 Stock Split 07.21", True),
    ("\n\nFund (EEM)\n3 for 1 Stock Split 1999", True),
    ("\n\nFund (EEM)\n3 for 1 Stock Split 2100", False),
])
def test_h2_other_date_rule(text, refused):
    assert (quality._MEMO_OTHER_DATE.search(text) is not None) is refused


@pytest.mark.parametrize("quoted", [
    QUOTED + " ０７.２１.２００８",
    QUOTED.replace("Emerging", "Emérging"),
    QUOTED.replace("Stock Split", "Stock\u00a0Split"),
], ids=["fullwidth-date", "non-ascii-fund-name", "nbsp-in-split-line"])
def test_h2_refuses_non_ascii_characters_in_the_memo_quotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quoted: str,
) -> None:
    _refused_everywhere(tmp_path, monkeypatch, ASCII_ERROR,
                        copy=MEMO.replace(QUOTED, quoted), quoted=quoted)
