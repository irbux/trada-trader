"""Fake vendor sources and temporary research repositories for the fetch, snapshot and guard tests."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, NamedTuple
from unittest.mock import patch

import trada_fetch
from trada.cli import main
from trada.clock import FixedClock
from trada.data.bars import regular_bar
from trada.data.cache import event_content_digest, events_to_rows
from trada.data.events import Split
from trada.prereg import load_registration
from trada.research import runner
from trada.research.ledger import init_ledger
from trada_fetch.source import EodhdSource, FakeOpener

from tests.support.backtest import calendar


SPIKE_DAY = date(2006, 1, 10)


class _SyntheticSource:
    """A fake vendor source backed by the registered synthetic walk over the whole
    registered span, so a delivery can pass the registered coverage check."""
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, prereg, *, spike_day=None, spike_price=D(1000)):
        from trada.data.synthetic import build_synthetic_history
        self.risk_free = prereg.risk_free_proxy
        # A literal historical date, not a new module constant, so the fixture also loads
        # against an older head (review 14). SHV's first trading session is 2007-01-11
        # (item 16); the fetch still requests from the inception 2007-01-05.
        self.shv_start = date(2007, 1, 11)
        symbols = list(prereg.symbols)
        if self.risk_free and self.risk_free not in symbols:
            symbols = symbols + [self.risk_free]
        fixture = {"schema": "trada/synthetic/1", "seed": 3, "symbols": symbols,
                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
        self.hist = build_synthetic_history(fixture, CAL, start=prereg.history_start,
                                            end=prereg.history_end)
        self.spike_day = spike_day
        self.spike_price = spike_price

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        bars = [b for b in self.hist.bars_of(symbol) if start <= b.day <= end]
        if symbol == self.risk_free:
            bars = [b for b in bars if b.day >= self.shv_start]
        if self.spike_day is not None and start <= self.spike_day <= end:
            bars = [regular_bar(b.day, self.spike_price, self.spike_price, self.spike_price,
                                self.spike_price, b.volume, self.spike_price)
                    if b.day == self.spike_day else b for b in bars]
        return tuple(bars)

    def fetch_events(self, symbol, start, end):
        return (), ()


class _StepSource(_SyntheticSource):
    """SPY steps up 10x on SPIKE_DAY and stays there: exactly one check-3 return flag.
    Every SPY bar is flat with vendor_adj_close equal to its close, so the adjustment
    checks agree and no other flag appears."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        out = []
        for b in bars:
            if b.close is None:
                out.append(b)
                continue
            price = b.close * 10 if b.day >= SPIKE_DAY else b.close
            out.append(regular_bar(b.day, price, price, price, price, b.volume, price))
        return tuple(out)


def _setup_flag(tmp_path, monkeypatch):
    from trada.prereg import load_registration
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _StepSource(p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    flags = [i for i in res["report"].issues if i.is_flag and i.check == 3]
    assert len(flags) == 1, [i.detail for i in flags]
    flag = flags[0]
    from trada.data.cache import bar_to_row, bar_content_digest
    bar = res["history"].bar_on(flag.symbol, flag.day)
    repd = bar_content_digest([bar_to_row(bar)])
    return repo, research, src, p, flag.record_digest, repd, bar.close


def _issuer_copy(research, body=b"issuer confirms the reported close on 2006-01-10"):
    sha = hashlib.sha256(body).hexdigest()
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / f"{sha}.txt").write_bytes(body)
    return sha


def _confirmation_toml(record_digest, replacement_digest, *, independent_source,
                       reviewer="qa", author="irbux", kind="confirm_reported_value", source_url=None):
    # The structured source_url holds exactly one URL (X1). By default it is the URL in
    # the reference; a test can pass an explicit (possibly invalid) source_url.
    if source_url is None:
        import re
        m = re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", independent_source)
        source_url = m.group(0) if m else ""
    lines = ['\n[[entry]]', f'kind = "{kind}"', f'record_digest = "{record_digest}"',
             f'source_url = "{source_url}"',
             f'independent_source = "{independent_source}"', f'reviewer = "{reviewer}"',
             f'replacement_digest = "{replacement_digest}"', f'author = "{author}"']
    return "\n".join(lines) + "\n"


def _append(repo, text):
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() + text, encoding="utf-8")


NOTICE = date(2006, 5, 1)  # before the decision session of the 2006-06-01 ex-date


def _setup_split(tmp_path, monkeypatch):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    issues = [i for i in res["report"].issues
              if i.check == 11 and i.detail.startswith("split not known")]
    assert len(issues) == 1, [i.detail for i in res["report"].issues]
    split = res["history"].splits["SPY"][0]
    return repo, research, src, p, issues[0], split


def _completed_digest(split, announced_on=NOTICE, kind="date_only", notice_time=None, **extra):
    completed = replace(split, announced_on=announced_on, evidence_kind=kind,
                        announced_at=notice_time, **extra)
    return event_content_digest(events_to_rows((), (completed,), ()))


def _supply_toml(record_digest, replacement_digest, *, announced_on, independent_source,
                 quoted, kind="date_only", notice_time="", reviewer="qa", author="irbux",
                 source_url=None, entry_kind="supply_missing_fact"):
    if source_url is None:
        m = re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", independent_source)
        source_url = m.group(0) if m else ""
    lines = ['\n[[entry]]', f'kind = "{entry_kind}"', f'record_digest = "{record_digest}"',
             f'source_url = "{source_url}"', f'independent_source = "{independent_source}"',
             f'reviewer = "{reviewer}"', f'replacement_digest = "{replacement_digest}"',
             f'author = "{author}"', f'announced_on = "{announced_on}"',
             f'announcement_evidence_kind = "{kind}"', f'quoted = "{quoted}"']
    if notice_time:
        lines.append(f'announcement_time = "{notice_time}"')
    return "\n".join(lines) + "\n"


def _good_supply(repo, research, issue, split, *, announced_on=NOTICE, kind="date_only",
                 notice_time="", reviewer="qa", author="irbux", source_url=None,
                 quoted=None, record_digest=None, replacement_digest=None,
                 entry_kind="supply_missing_fact"):
    from datetime import time
    # The quotation states exactly one date (the notice date) and, for date_time, exactly
    # one US Eastern time (item 17: one fact per quotation, the evidence supports both).
    statement = f"issuer announces the split on {announced_on.isoformat()}"
    if kind == "date_time" and notice_time:
        statement += f" at {notice_time} ET"
    sha = _issuer_copy(research, statement.encode())
    if quoted is None:
        quoted = statement
    repd = replacement_digest if replacement_digest is not None else _completed_digest(
        split, announced_on=announced_on, kind=kind,
        notice_time=time.fromisoformat(notice_time) if notice_time else None)
    rd = record_digest if record_digest is not None else issue.record_digest
    _append(repo, _supply_toml(rd, repd, announced_on=announced_on.isoformat(),
                               kind=kind, notice_time=notice_time, reviewer=reviewer,
                               author=author, source_url=source_url, quoted=quoted,
                               entry_kind=entry_kind,
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    return sha


CORRECT_DAY = date(2006, 1, 10)


class _CorrectSource(_SyntheticSource):
    """SPY jumps to 200 on CORRECT_DAY (a check-3 large move) with low 95 and high 205,
    so a corrected close can lie within the range. Every bar keeps vendor_adj_close equal
    to its close and there are no events, so the adjustment checks agree."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        out = []
        for b in bars:
            if b.day == CORRECT_DAY and b.close is not None:
                out.append(regular_bar(b.day, D(200), D(205), D(95), D(200), b.volume, D(200)))
            else:
                out.append(b)
        return tuple(out)


class _CentCorrectSource(_SyntheticSource):
    """SPY trades near 19.30 around CORRECT_DAY, which carries the delivered close 24.24
    (a check-3 large move) with low 20.10 and high 24.24: the EEM 2008-10-28 shape. A
    corrected close of 23.34 lies within the range and within a fifth of both neighbors,
    so after the correction only the corrected bar's own flag remains (confirmed)."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        prior = next(b.close for b in bars if b.day == date(2006, 1, 9))
        scale: D = D("19.30") / prior

        def scaled(price: D) -> D:
            return (price * scale).quantize(D("0.000001"))

        out = []
        for b in bars:
            if b.day == CORRECT_DAY:
                out.append(regular_bar(b.day, D("20.64"), D("24.24"), D("20.10"), D("24.24"),
                                       b.volume, D("24.24")))
            else:
                out.append(regular_bar(b.day, scaled(b.open), scaled(b.high), scaled(b.low),
                                       scaled(b.close), b.volume, scaled(b.vendor_adj_close)))
        return tuple(out)


def _setup_correct(tmp_path, monkeypatch, *, source_cls=_CorrectSource):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = source_cls(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    flags = [i for i in res["report"].issues if i.check == 3
             and i.detail.startswith("close-to-close change") and i.day == CORRECT_DAY]
    assert len(flags) == 1, [i.detail for i in res["report"].issues]
    bar = res["history"].bar_on("SPY", CORRECT_DAY)
    return repo, research, src, p, flags[0], bar


def _corrected_digest(bar, close):
    from trada.data.cache import bar_to_row, bar_content_digest
    return bar_content_digest([bar_to_row(replace(bar, close=close))])


def _two_copies(research, close_str):
    sha1 = _issuer_copy(research, f"issuer one reports the close {close_str} on 2006-01-10".encode())
    sha2 = _issuer_copy(research, f"issuer two reports the close {close_str} on 2006-01-10".encode())
    return sha1, sha2


def _correct_toml(record_digest, replacement_digest, *, corrected_close, sha1, sha2,
                  quoted1=None, quoted2=None, url1="https://issuer-one.example/notice",
                  url2="https://issuer-two.example/notice", reviewer="qa", author="irbux"):
    q1 = quoted1 if quoted1 is not None else f"the close {corrected_close}"
    q2 = quoted2 if quoted2 is not None else f"the close {corrected_close}"
    lines = ['\n[[entry]]', 'kind = "correct_fact"', f'record_digest = "{record_digest}"',
             f'source_url = "{url1}"',
             f'independent_source = "issuer one notice 2026-12-08 sha256:{sha1}"',
             f'quoted = "{q1}"',
             f'source_url_2 = "{url2}"',
             f'independent_source_2 = "issuer two notice 2026-12-08 sha256:{sha2}"',
             f'quoted_2 = "{q2}"',
             f'corrected_close = "{corrected_close}"',
             f'replacement_digest = "{replacement_digest}"',
             f'reviewer = "{reviewer}"', f'author = "{author}"']
    return "\n".join(lines) + "\n"


EX = date(2006, 6, 1)


class _SplitSource(_SyntheticSource):
    def __init__(self, prereg, *, announced=date(2006, 5, 1), symbols=("SPY",)):
        super().__init__(prereg)
        self.split = Split("SPY", EX, D(1), D(4), announced_on=announced,
                           evidence_kind="date_only" if announced else None)
        self.split_symbols = symbols

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol not in self.split_symbols:
            return bars
        inv = D(1) / self.split.factor
        out = []
        for b in bars:
            if b.day >= EX and b.close is not None:
                out.append(regular_bar(b.day, b.open * inv, b.high * inv, b.low * inv,
                                       b.close * inv, b.volume, b.vendor_adj_close))
            else:
                out.append(b)
        return tuple(out)

    def fetch_events(self, symbol, start, end):
        if symbol in self.split_symbols and start <= EX <= end:
            return (), (self.split,)
        return (), ()


REPO = Path(__file__).resolve().parent.parent.parent


def _env(tmp_path, monkeypatch):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    return repo, research, p


def _capture(fn, *a, **kw):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = fn(*a, **kw)
    return rc, o.getvalue(), e.getvalue()


def _bars(src, *, adapter=True):
    kw = {"start": START, "end": END} if adapter else {}
    return _capture(trada_fetch.main, "bars", source_obj=src, **kw)


def _snapshot(src):
    return _capture(trada_fetch.main, "snapshot", source_obj=src)


def _authorize(repo, out):
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    h = vf.read_text() if vf.exists() else 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
    vf.write_text(h + _entry_block(out))
    _commit(repo, "vintage")
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()


def _guarded(repo, monkeypatch, capsys, *, variant="all", config=None, reg=None, pair=None):
    monkeypatch.chdir(repo)
    argv = ["--config", str(config or repo / "config" / "trada.toml"), "backtest",
            "--prereg", str(reg or repo / "prereg" / "base-trend-001.toml"),
            "--window", "train-1", "--variant", variant, "--json"]
    if pair:
        argv += ["--pair", pair]
    books = []
    true_run = runner.run_backtest

    def observe(*a, **kw):
        r = true_run(*a, **kw)
        books.append(r)
        return r

    with patch.object(runner, "run_backtest", side_effect=observe):
        code = main(argv)
    cap = capsys.readouterr()
    return code, cap.out, cap.err, books


def _accepted(tmp_path, monkeypatch, src, *, adapter=True):
    """Fetch, snapshot and commit a clean vintage; return (repo, research, p, head)."""
    repo, research, p = _env(tmp_path, monkeypatch)
    rc, out, err = _bars(src, adapter=adapter)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    return repo, research, p, head


def _refused_records(ledger, n):
    new = ledger.records()[n:]
    refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
    starts = [r for r in new if r["type"] in ("run_started", "run_completed")]
    return refused, starts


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


UTC = __import__("datetime").timezone.utc


NOW = __import__("datetime").datetime(2026, 12, 9, 12, tzinfo=UTC)


class _FakeSource:
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, symbols):
        self.symbols = symbols

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        days = CAL.sessions_between(start, end)
        return tuple(regular_bar(d, D(100), D(101), D(99), D(100), D(1000), D(100)) for d in days)

    def fetch_events(self, symbol, start, end):
        return (), ()


def _fetch_env(tmp_path, monkeypatch, *, with_build=True, with_ledger=True):
    """A temp repo with a committed proposal, approval (2) and reviewed build (3), plus a
    ledger whose genesis matches the registration. The guard binds hashes, not git."""
    import hashlib
    import uuid
    import trada
    from trada.config import SizingConfig, load_limits
    from trada.prereg import load_registration
    from trada.research.guard import settings_digest, source_tree_digest
    base = tmp_path / uuid.uuid4().hex
    repo = base / "repo"
    (repo / "prereg").mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-001.evidence.md", "base-trend-001.resolutions.toml"):
        (repo / "prereg" / name).write_bytes((REPO / "prereg" / name).read_bytes())
    import shutil
    shutil.copytree(REPO / "config", repo / "config")

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    def commit(msg):
        git("add", "-A")
        git("commit", "-qm", msg)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                              text=True, check=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    proposal = commit("proposal")

    def sha(name):
        return hashlib.sha256((repo / "prereg" / name).read_bytes()).hexdigest()

    (repo / "prereg" / "base-trend-001.approval.toml").write_text(
        'schema = "trada/prereg-approval/1"\nregistration = "base-trend-001"\n'
        f'proposal_commit = "{proposal}"\n'
        f'registration_sha256 = "{sha("base-trend-001.toml")}"\n'
        f'evidence_sha256 = "{sha("base-trend-001.evidence.md")}"\n'
        f'resolutions_initial_sha256 = "{sha("base-trend-001.resolutions.toml")}"\n'
        'approved_by = "irbux"\napproved_on = "2026-12-09"\ngate = "test"\n')
    commit("approval")

    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    package_dir = Path(trada.__file__).resolve().parent
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    if with_build:
        (repo / "prereg" / "base-trend-001.build.toml").write_text(
            'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
            f'code_commit = "{proposal}"\n'
            f'source_tree_digest = "{source_tree_digest(package_dir)}"\n'
            f'settings_digest = "{settings_digest(p, limits, sizing)}"\n'
            'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
        commit("build")
    research = base / "research"
    research.mkdir()
    if with_ledger:
        init_ledger(research, FixedClock(NOW), p.id, p.sha256)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_PREREG_DIR", str(repo / "prereg"))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(base / "cache"))
    return repo, research


def _field_evidence(research, prereg, *, fee=False, drop=None, range_start=None):
    """Write dated vendor field evidence + saved copies under acceptance/ (item 8)."""
    import hashlib
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    fd = prereg.field_definitions
    fields = {}
    for name in ("open", "close", "volume"):
        if drop == name:
            continue
        copy = f"field-{name}.txt"
        body = f"vendor {name} definition: {fd[name]}".encode()
        (acc / copy).write_bytes(body)
        sha = hashlib.sha256(body).hexdigest()
        address = f"https://vendor.example/doc#{name}"
        if fee:
            sha = prereg.fees.document_sha256
            address = prereg.raw["fees"]["schedule"]
        fields[name] = {"address": address, "retrieved_on": "2026-12-08", "sha256": sha,
                        "copy": copy, "quoted": fd[name]}
    evidence = {"schema": "trada/field-evidence/1",
                "range_start": range_start or prereg.history_start.isoformat(),
                "range_end": prereg.history_end.isoformat(),
                "close_form": fd["close_accepted_forms"][0], "fields": fields}
    path = research / "field-evidence.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return path


def _passing_fetch_env(tmp_path, monkeypatch, *, spike_day=None):
    from trada.prereg import load_registration
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _SyntheticSource(p, spike_day=spike_day)
    evidence = _field_evidence(research, p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(evidence))
    return repo, research, src, p


Order = tuple[str, str, str, str]
"""One submitted order: session, symbol, side and quantity."""


class Handoff(NamedTuple):
    """The read-only result of one real all-variants run. Shared fixtures hand the
    same instance to several tests, so every collection is a tuple or a mapping proxy."""

    file_digests: tuple[tuple[str, str, str], ...]
    visible_issues: tuple[Mapping[str, Any], ...]
    orders: tuple[tuple[tuple[Order, ...], tuple[Order, ...]], ...]
    doc: Mapping[str, Any]


def _orders(book: Any) -> tuple[tuple[Order, ...], tuple[Order, ...]]:
    """The submitted orders of one variant: filled and unfilled, by session, symbol,
    side and quantity (review 14 / SME 13)."""
    filled = tuple((str(t.day), t.symbol, t.side, str(t.qty)) for t in book.trades)
    unfilled = tuple((r["day"], r["symbol"], r["side"], str(r["qty"])) for r in book.unfilled_orders)
    return filled, unfilled


def handoff(tmp_path, monkeypatch, src, *, damage_later=None) -> Handoff:
    """Fetch ``src``, snapshot and accept vintage 1, and run all 6 variants of train-1
    with --json. ``damage_later`` changes the cache folder after the fetch."""
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    rc, out, err = _bars(src)
    assert rc == 0, (rc, out, err)
    if damage_later is not None:
        damage_later(Path(os.environ["TRADA_CACHE_DIR"]))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    monkeypatch.setenv("TRADA_CODE_COMMIT", _authorize(repo, out))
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
        code, out, err = _capture(main, ["--config", str(REPO / "config" / "trada.toml"), "backtest",
                                         "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                                         "--window", "train-1", "--variant", "all", "--json"])
    assert code == 0, out + err
    # The training file bytes (not the retrieval timestamp) bind the training input.
    file_digests = tuple(sorted((f["symbol"], f["kind"], f["sha256"]) for f in snap_manifest["files"]))
    return Handoff(file_digests=file_digests,
                   visible_issues=tuple(MappingProxyType(i) for i in report["visible_issues"]),
                   orders=tuple(_orders(b) for b in books),
                   doc=MappingProxyType(json.loads(out)))
