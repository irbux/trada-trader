"""Test support for the base-trend-002 data path (schema 8, draft 1.4 and 1.5).

A temporary repository holds base-trend-001.toml (the predecessor), the 4 shipped
base-trend-002 files, a base-trend-002 build entry and a ledger for base-trend-002. A
synthetic EODHD-like source delivers the registered span; its EEM close on 2008-10-28 is
the registered 23.34 USD. Kibot files and receipts are written from the delivered bars, so
every field is in band unless a test changes it. Private quotation files are written below
<research>/acceptance/ by their SHA-256. All data is synthetic; no test uses the network.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import trada
import trada_fetch
from trada.canonical import canonical_dumps
from trada.clock import FixedClock
from trada.config import SizingConfig, load_limits
from trada.data.cache import bar_content_digest, bar_to_row
from trada.prereg import load_registration
from trada.research.guard import settings_digest, source_tree_digest
from trada.research.ledger import init_ledger
from tests.support.backtest import calendar
from tests.test_review_round5_research import _SyntheticSource

REPO = Path(__file__).resolve().parents[2]
PREREG = REPO / "prereg"
PKG = Path(trada.__file__).resolve().parent
CAL = calendar()
SEAL = date(2011, 2, 1)
FIXED_SYMBOL = "EEM"
FIXED_DAY = date(2008, 10, 28)
FIXED_CLOSE = D("23.34")
BT2 = "base-trend-002"
NOW = __import__("datetime").datetime(2026, 12, 12, 12, tzinfo=__import__("datetime").timezone.utc)
Q = D("0.0001")


class Bt2Source(_SyntheticSource):
    """The synthetic vendor with the adapter identity of EODHD. EEM is scaled so that its
    close on 2008-10-28 is the registered fixed close (or ``fixed_close``). ``changes``
    maps (symbol, day) to a function of the delivered bar."""
    name = "eodhd"
    data_host = "eodhd.com"
    plan = "EOD Historical Data: All World"
    terms_version = "2026-12-08"

    def __init__(self, prereg, *, fixed_close=FIXED_CLOSE, changes=None):
        super().__init__(prereg)
        self.fixed_close = fixed_close
        self.changes = dict(changes or {})
        base = self.hist.bar_on(FIXED_SYMBOL, FIXED_DAY).close
        self.scale = FIXED_CLOSE / base

    def _scaled(self, bar):
        def s(v):
            return (v * self.scale).quantize(Q) if v is not None else None
        close = s(bar.close)
        out = replace(bar, open=s(bar.open), high=s(bar.high), low=s(bar.low), close=close,
                      vendor_adj_close=close)
        if bar.day == FIXED_DAY:
            c = self.fixed_close
            out = replace(out, close=c, high=max(out.high, c), low=min(out.low, c), vendor_adj_close=c)
        return out

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol == FIXED_SYMBOL:
            bars = tuple(self._scaled(b) for b in bars)
        if self.changes:
            bars = tuple(self.changes[(symbol, b.day)](b) if (symbol, b.day) in self.changes else b
                         for b in bars)
        return bars


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_build(prereg_dir: Path, registration_id: str = BT2) -> None:
    p = load_registration(prereg_dir / f"{registration_id}.toml")
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    (prereg_dir / f"{registration_id}.build.toml").write_text(
        'schema = "trada/prereg-build/1"\n'
        f'registration = "{registration_id}"\n'
        'code_commit = "0000000"\n'
        f'source_tree_digest = "{source_tree_digest(PKG)}"\n'
        f'settings_digest = "{settings_digest(p, limits, sizing)}"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-12"\n')


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo: Path, msg: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def bt2_repo(tmp_path: Path, monkeypatch) -> tuple[Path, Path, object]:
    """The temporary repository, the research folder (with a base-trend-002 ledger) and
    the loaded registration. The environment points fetch at them."""
    import uuid
    base = tmp_path / uuid.uuid4().hex
    repo = base / "repo"
    folder = repo / "prereg"
    folder.mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-002.toml", "base-trend-002.evidence.md",
                 "base-trend-002.resolutions.toml", "base-trend-002.approval.toml"):
        shutil.copy(PREREG / name, folder / name)
    shutil.copytree(REPO / "config", repo / "config")
    write_build(folder)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    commit(repo, "registration")
    p = load_registration(folder / "base-trend-002.toml")
    research = base / "research"
    research.mkdir()
    init_ledger(research, FixedClock(NOW), p.id, p.sha256)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_PREREG_DIR", str(folder))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(base / "cache"))
    monkeypatch.setenv("TRADA_REGISTRATION", BT2)
    return repo, research, p


def required_symbols(p) -> tuple[str, ...]:
    symbols = tuple(p.symbols)
    if p.risk_free_proxy and p.risk_free_proxy not in symbols:
        symbols += (p.risk_free_proxy,)
    return symbols


def kibot_rows(src, p, symbol, *, changes=None, drop=()):
    """The Kibot rows of 1 symbol from the delivered bars: open and close equal the vendor,
    so every field is in band. ``changes`` maps a day to (open, close); ``drop`` removes days."""
    rows = []
    for bar in src.fetch_bars(symbol, p.history_start, SEAL):
        if bar.day in drop:
            continue
        o, c = (changes or {}).get(bar.day, (bar.open, bar.close))
        if o is None or c is None:
            o = c = D("50")
        hi = max(o, c, bar.high or o)
        lo = min(o, c, bar.low or o)
        rows.append((bar.day, o, hi, lo, c, bar.volume or D(0)))
    return rows


def kibot_bytes(rows) -> bytes:
    return "".join(f"{d.month:02d}/{d.day:02d}/{d.year},{o},{h},{lo},{c},{v}\r\n"
                   for d, o, h, lo, c, v in rows).encode("ascii")


def receipt_for(symbol, raw, rows, *, url=None, **over):
    first = rows[0][0].isoformat() if rows else "2005-01-03"
    last = rows[-1][0].isoformat() if rows else "2011-02-01"
    doc = {"url": url or ("https://api.kibot.com/?action=history&symbol=" + symbol
                          + "&interval=daily&startdate=2005-01-03&enddate=2011-02-01&unadjusted=1"),
           "retrieved_on": "2026-12-11", "sha256": sha(raw), "rows": len(rows),
           "first": first, "last": last}
    doc.update(over)
    return json.dumps(doc).encode()


def write_kibot(research: Path, src, p, *, changes=None, drop=None, raw_override=None,
                receipt_override=None) -> dict:
    """Write 1 Kibot file and receipt for each required symbol. Return the second_source
    part of the field evidence. ``changes``/``drop`` are per symbol."""
    acc = research / "acceptance" / "second-source"
    acc.mkdir(parents=True, exist_ok=True)
    files = {}
    for symbol in required_symbols(p):
        rows = kibot_rows(src, p, symbol, changes=(changes or {}).get(symbol),
                          drop=(drop or {}).get(symbol, ()))
        raw = (raw_override or {}).get(symbol) or kibot_bytes(rows)
        receipt = (receipt_override or {}).get(symbol) or receipt_for(symbol, raw, rows)
        (acc / f"{symbol}.csv").write_bytes(raw)
        (acc / f"{symbol}.json").write_bytes(receipt)
        files[symbol] = {"copy": f"second-source/{symbol}.csv", "sha256": sha(raw),
                         "receipt": f"second-source/{symbol}.json", "receipt_sha256": sha(receipt)}
    return {"name": "kibot_unadjusted_daily", "files": files}


def write_evidence(research: Path, p, second, *, source="eodhd", counts=None, drop_counts=False,
                   counts_sha=None, extra=None, schema="trada/field-evidence/2") -> Path:
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    fd = p.field_definitions
    fields = {}
    for name in ("open", "close", "volume"):
        body = f"vendor {name} definition: {fd[name]}".encode()
        (acc / f"field-{name}.txt").write_bytes(body)
        fields[name] = {"address": f"https://vendor.example/doc#{name}", "retrieved_on": "2026-12-12",
                        "sha256": sha(body), "copy": f"field-{name}.txt", "quoted": fd[name]}
    info = acc / "information"
    info.mkdir(exist_ok=True)
    count_bytes = json.dumps(counts or {"gld_sponsor": {"agree": 1116, "of": 1531},
                                        "bloomberg": {"agree": 19, "of": 40}}).encode()
    (info / "counts.json").write_bytes(count_bytes)
    evidence = {"schema": schema, "source": source,
                "range_start": p.history_start.isoformat(), "range_end": p.history_end.isoformat(),
                "fields": fields, "second_source": second}
    if not drop_counts:
        evidence["reference_counts"] = {"copy": "information/counts.json",
                                        "sha256": counts_sha or sha(count_bytes)}
    evidence.update(extra or {})
    path = research / "field-evidence.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return path


def capture(fn, *a, **kw):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = fn(*a, **kw)
    return rc, o.getvalue(), e.getvalue()


@dataclass
class Env:
    repo: Path
    research: Path
    p: object
    src: Bt2Source
    monkeypatch: object

    @property
    def prereg_dir(self) -> Path:
        return self.repo / "prereg"

    @property
    def cache(self) -> Path:
        return Path(os.environ["TRADA_CACHE_DIR"])

    def check(self):
        return capture(trada_fetch.main, "check", source_obj=self.src)

    def snapshot(self):
        return capture(trada_fetch.main, "snapshot", source_obj=self.src)

    def result(self):
        return trada_fetch._check_generation(self.p, self.prereg_dir, self.cache, self.research,
                                             source_obj=self.src)

    def append(self, text: str) -> None:
        path = self.prereg_dir / "base-trend-002.resolutions.toml"
        path.write_text(path.read_text() + text, encoding="utf-8")

    def findings(self, reason=None, symbol=None, field=None):
        res = self.result()
        out = [i for i in res["raw_report"].issues if i.check == 12]
        if reason:
            out = [i for i in out if i.inputs["reason"] == reason]
        if symbol:
            out = [i for i in out if i.symbol == symbol]
        if field:
            out = [i for i in out if i.inputs["field"] == field]
        return out

    def bar(self, symbol, day):
        return self.result()["delivered"].bar_on(symbol, day)

    def report(self):
        snap = self.research / "snapshots" / "vintage-1" / "report.json"
        return json.loads(snap.read_text())


def passing_env(tmp_path, monkeypatch, *, source_kwargs=None, kibot_changes=None,
                kibot_drop=None, fetch=True) -> Env:
    repo, research, p = bt2_repo(tmp_path, monkeypatch)
    src = Bt2Source(p, **(source_kwargs or {}))
    second = write_kibot(research, src, p, changes=kibot_changes, drop=kibot_drop)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(research, p, second)))
    env = Env(repo, research, p, src, monkeypatch)
    if fetch:
        rc, out, err = capture(trada_fetch.main, "bars", source_obj=src)
        assert rc == 0, (rc, out, err)
    return env


# --- private files and entries ---------------------------------------------------------

def issuer_copy(research: Path, body: str) -> str:
    raw = body.encode()
    digest = sha(raw)
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / f"{digest}.txt").write_bytes(raw)
    return digest


def quotation_file(research: Path, doc: dict) -> str:
    raw = canonical_dumps(doc).encode()
    digest = sha(raw)
    (research / "acceptance" / f"{digest}.json").write_bytes(raw)
    return digest


def bar_digest(bar) -> str:
    return bar_content_digest([bar_to_row(bar)])


def attestation(field, *, reviewer="qa", multiplier="1", share_basis="shares as traded on the session"):
    return {"reviewer": reviewer, "field": field, "share_basis": share_basis,
            "share_multiplier": multiplier}


def entry_toml(**kw) -> str:
    lines = ["\n[[entry]]"]
    for key, value in kw.items():
        if value is None:
            continue
        lines.append(f'{key} = "{value}"')
    return "\n".join(lines) + "\n"


def confirm(env: Env, finding, *, value=None, copy_text=None, quoted=None, cell=None,
            multiplier="1", host="https://prices.example/history", reviewer="qa", author="irbux",
            symbol=None, session=None, field=None, replacement=None, att=None, doc_over=None,
            quotation_sha=None, source_url=None, write_file=True) -> dict:
    """A check-12 confirm_reported_value with its private quotation file. By default the
    copy is a table whose Close column holds the delivered value, and the quotation is
    the bare cell."""
    f = finding.inputs["field"]
    bar = env.bar(finding.symbol, finding.day)
    delivered = getattr(bar, f) if value is None else value
    label = {"open": "Open", "close": "Close"}[f] if f in ("open", "close") else "Close"
    number = str(delivered.quantize(D("0.01"))) if quoted is None else None
    if copy_text is None:
        copy_text = (f"Date | {label} | Volume\n{finding.day.isoformat()} | <td>{number}</td> | 1000\n")
    copy_sha = issuer_copy(env.research, copy_text)
    if quoted is None:
        quoted = number
    doc = {"schema": "trada/quotation/1", "finding_digest": finding.record_digest, "field": f,
           "quotations": [{"copy_sha256": copy_sha, "quoted": quoted,
                           "cell": cell or {"kind": "column_header", "label": label}}],
           "attestation": att or attestation(f, reviewer=reviewer, multiplier=multiplier)}
    doc.update(doc_over or {})
    qsha = quotation_sha or (quotation_file(env.research, doc) if write_file else "0" * 64)
    text = entry_toml(kind="confirm_reported_value", record_digest=finding.record_digest,
                      source_url=source_url or host,
                      independent_source=f"{host} 2026-12-12 sha256:{copy_sha}",
                      reviewer=reviewer, replacement_digest=replacement or bar_digest(bar),
                      author=author, symbol=symbol or finding.symbol,
                      session=session or finding.day.isoformat(), field=field or f,
                      share_multiplier=multiplier, quotation_sha256=qsha)
    env.append(text)
    return {"doc": doc, "quotation_sha": qsha, "copy_sha": copy_sha, "text": text}


def correct(env: Env, record_digest, symbol, day, field, new_value, *, quoted_values=None,
            hosts=("https://alpha.example/q", "https://beta.example/q"), reviewer="qa",
            author="irbux", replacement=None, doc_over=None, cells=None, entry_field=None,
            write_replacement=True, copy_texts=None, bar=None) -> dict:
    """A schema-8 correct_fact with 2 sources and its private quotation file. ``copy_texts``
    replaces the saved copy of a source."""
    bar = bar if bar is not None else env.bar(symbol, day)
    label = {"open": "Open", "close": "Close"}[field]
    q = quoted_values or (str(new_value), str(new_value))
    shas = []
    for k, (host, number) in enumerate(zip(hosts, q)):
        text = (copy_texts or [None, None])[k] or f"source {k} {symbol} {day.isoformat()}\n{label}: {number}\n"
        shas.append(issuer_copy(env.research, text))
    doc = {"schema": "trada/quotation/1", "finding_digest": record_digest, "field": field,
           "quotations": [{"copy_sha256": s, "quoted": number,
                           "cell": (cells or [None, None])[k] or {"kind": "column_header", "label": label}}
                          for k, (s, number) in enumerate(zip(shas, q))],
           "attestation": attestation(field, reviewer=reviewer)}
    if write_replacement:
        doc["replacement"] = str(new_value)
    doc.update(doc_over or {})
    qsha = quotation_file(env.research, doc)
    corrected = replace(bar, **{field: D(str(new_value))})
    text = entry_toml(kind="correct_fact", record_digest=record_digest, source_url=hosts[0],
                      independent_source=f"{hosts[0]} 2026-12-12 sha256:{shas[0]}",
                      reviewer=reviewer, replacement_digest=replacement or bar_digest(corrected),
                      author=author, source_url_2=hosts[1],
                      independent_source_2=f"{hosts[1]} 2026-12-12 sha256:{shas[1]}",
                      symbol=symbol, session=day.isoformat(), field=entry_field or field,
                      quotation_sha256=qsha)
    env.append(text)
    return {"doc": doc, "quotation_sha": qsha, "shas": shas, "text": text}


def authorize(repo: Path, out: str) -> str:
    from tests.test_prb_sealing import _entry_block
    vf = repo / "prereg" / "base-trend-002.vintages.toml"
    head = vf.read_text() if vf.exists() else 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-002"\n'
    vf.write_text(head + _entry_block(out))
    return commit(repo, "vintage")


def guard(env: Env):
    """The guard result for base-trend-002 with the shipped config."""
    from trada.research.guard import authorize_real_run
    from trada_fetch.source_url import validate_source_url
    p = env.p
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    return authorize_real_run(prereg_dir=env.prereg_dir, registration_id=BT2, limits=limits,
                              sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                              calendar=CAL, research_dir=env.research, package_dir=PKG,
                              window="train-1", pair=(1, 0), source_url_validator=validate_source_url)


def accept(env: Env) -> str:
    """Snapshot and commit the vintage entry; return the printed snapshot output."""
    rc, out, err = env.snapshot()
    assert rc == 0, (rc, out, err)
    authorize(env.repo, out)
    return out


def rewrite_report(env: Env, change) -> None:
    """Change the accepted report and keep its digest equal to the vintage entry and the
    ledger record: an incomplete report must fail on its content (draft 1.5)."""
    from trada.canonical import hash_canonical
    snap = env.research / "snapshots" / "vintage-1"
    path = snap / "report.json"
    path.chmod(0o644)
    doc = json.loads(path.read_text())
    old = hash_canonical(doc)
    change(doc)
    path.write_text(canonical_dumps(doc), encoding="utf-8")
    path.chmod(0o444)
    new = hash_canonical(doc)
    vf = env.prereg_dir / "base-trend-002.vintages.toml"
    vf.write_text(vf.read_text().replace(old, new))
    if git(env.repo, "status", "--porcelain"):
        commit(env.repo, "rewritten report")
    _rewrite_ledger(env.research / "ledger" / "run-ledger.jsonl", old, new)


def _rewrite_ledger(ledger: Path, old: str, new: str) -> None:
    from trada.journal import record_hash, GENESIS_HASH
    lines = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
    prev = GENESIS_HASH
    out = []
    for rec in lines:
        if rec["type"] == "vintage_accepted" and rec["data"].get("acceptance_report_digest") == old:
            rec["data"]["acceptance_report_digest"] = new
        rec["prev_hash"] = prev
        body = {k: v for k, v in rec.items() if k != "hash"}
        rec["hash"] = record_hash(body)
        prev = rec["hash"]
        out.append(canonical_dumps(rec))
    ledger.write_text("\n".join(out) + "\n")


def rewrite_bound_bars(env: Env, change) -> None:
    """Change ``bound_bars`` in the newest ``vintage_accepted`` record and recompute the chain."""
    from trada.journal import GENESIS_HASH, record_hash
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    lines = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
    target = max(i for i, rec in enumerate(lines) if rec["type"] == "vintage_accepted")
    change(lines[target]["data"]["bound_bars"])
    prev = GENESIS_HASH
    out = []
    for rec in lines:
        rec["prev_hash"] = prev
        body = {k: v for k, v in rec.items() if k != "hash"}
        rec["hash"] = record_hash(body)
        prev = rec["hash"]
        out.append(canonical_dumps(rec))
    ledger.write_text("\n".join(out) + "\n")
