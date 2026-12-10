"""trada_fetch: the only network code (design C.2, Q8, A.11).

An isolated import namespace in the same distribution. Only the handler of
``trada fetch`` imports it, and only when the command runs. It uses urllib.request
and HTTPS only, with an injected opener so tests use a fake. The ``trada`` package
never imports this package.

The order of steps (A.11, coordinator answer Q1): ``fetch bars`` and ``fetch
check`` need commit 2 (the approval), commit 3 (the build authorization) and the
run ledger; they do NOT need a vintage. The owner accepts vintage 1 after fetch
and check (commit 4). Only the real-data backtest run needs an accepted vintage.
"""

from __future__ import annotations

import os
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from trada_fetch.source import EodhdSource, FakeOpener, SourceError

SEAL_AFTER = date(2011, 2, 1)


def _prerequisites(research: Path, prereg_dir: Path) -> list[str]:
    """A.11 step 5 / Q1: the committed approval (2), the committed reviewed build (3)
    and a ledger whose identity matches the registration. Not a vintage (finding 1)."""
    from trada.research.guard import check_fetch_authorization
    import trada
    package_dir = Path(trada.__file__).resolve().parent
    return check_fetch_authorization(repo_dir=prereg_dir.parent, prereg_dir=prereg_dir,
                                     research_dir=research, package_dir=package_dir)


def _dirs() -> tuple[Path, Path, Path]:
    research = Path(os.environ["TRADA_RESEARCH_DIR"])
    prereg = Path(os.environ.get("TRADA_PREREG_DIR", "prereg"))
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    return research, prereg, cache


def _ledger(research: Path):
    from trada.clock import SystemClock
    from trada.research.ledger import Ledger
    return Ledger(research, SystemClock())


def _generation_id(cache: Path, source: str) -> str:
    base = cache / "v1" / source / "generations"
    n = len([p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".staging")]) if base.is_dir() else 0
    return f"g{n + 1}"


def _fetch_bars(source_obj, prereg, cache: Path, research: Path, start: date, end: date) -> int:
    from trada.canonical import hash_canonical
    from trada.data.cache import (GenerationMeta, PinnedReader, read_current, write_generation,
                                  CacheError, bar_to_row, events_to_rows, bar_content_digest,
                                  event_content_digest)
    from trada.data.calendar import load_calendar
    import trada.data
    calendar = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    bars, dividends, splits = {}, {}, {}
    for symbol in prereg.symbols:
        bars[symbol] = source_obj.fetch_bars(symbol, start, end)
        divs, spl = source_obj.fetch_events(symbol, start, end)
        dividends[symbol], splits[symbol] = divs, spl
    # Compare the registered content with the prior generation: additions, removals and
    # revisions of bars and events. A restated volume or adjusted close is not a content
    # revision. A failure to open an existing prior generation is an error, not skipped
    # (finding 15).
    differences: list[dict] = []
    try:
        prev_id = read_current(cache, source_obj.name)
    except CacheError:
        prev_id = None
    if prev_id is not None:
        previous = PinnedReader(cache, source_obj.name, prev_id)
        for symbol in prereg.symbols:
            old_bars = {b.day.isoformat(): bar_content_digest([bar_to_row(b)])
                      for b in previous.bars(symbol)}
            new_bars = {b.day.isoformat(): bar_content_digest([bar_to_row(b)])
                      for b in bars[symbol]}
            for day in sorted(set(old_bars) | set(new_bars)):
                if day not in old_bars:
                    differences.append({"symbol": symbol, "date": day, "change": "added"})
                elif day not in new_bars:
                    differences.append({"symbol": symbol, "date": day, "change": "removed"})
                elif old_bars[day] != new_bars[day]:
                    differences.append({"symbol": symbol, "date": day, "change": "revised"})
            od, osp, ot = previous.events(symbol)
            old_ev = {(r["kind"], r["ex_date"]): event_content_digest([r])
                      for r in events_to_rows(od, osp, ot)}
            new_ev = {(r["kind"], r["ex_date"]): event_content_digest([r])
                      for r in events_to_rows(dividends[symbol], splits[symbol], ())}
            for key in sorted(set(old_ev) | set(new_ev)):
                day = key[1]
                if key not in old_ev:
                    differences.append({"symbol": symbol, "date": day, "change": "added", "kind": key[0]})
                elif key not in new_ev:
                    differences.append({"symbol": symbol, "date": day, "change": "removed", "kind": key[0]})
                elif old_ev[key] != new_ev[key]:
                    differences.append({"symbol": symbol, "date": day, "change": "revised", "kind": key[0]})
    meta = GenerationMeta(source_obj.name, prereg.data_plan, "2026-12-08",
                          datetime.now(timezone.utc).isoformat(), end.isoformat(),
                          calendar.name, calendar.version, calendar.sha256)
    gen_id = _generation_id(cache, source_obj.name)
    manifest = write_generation(cache, gen_id, meta, bars=bars, dividends=dividends, splits=splits)
    visible = [d for d in differences if d["date"] <= SEAL_AFTER.isoformat()]
    sealed = [d for d in differences if d["date"] > SEAL_AFTER.isoformat()]
    sealed_digest = hash_canonical(sealed)
    ledger = _ledger(research)
    ledger.append("fetch", {"generation_id": gen_id, "generation_digest": manifest["generation_digest"],
                            "visible_differences": visible, "sealed_digest": sealed_digest})
    # The same sealed receipt for zero and nonzero later revisions: it does not disclose
    # whether a later revision exists (finding 15 / SME 7).
    sealed_dir = research / "sealed"
    sealed_dir.mkdir(parents=True, exist_ok=True)
    (sealed_dir / f"{gen_id}.json").write_text(__import__("json").dumps(sealed), encoding="utf-8")
    ledger.append("sealed_detail", {"digest": sealed_digest, "generation_id": gen_id})
    print(f"fetch bars: generation {gen_id} written")
    for d in visible:
        print(f"  revised earlier row {d['symbol']} {d['date']}")
    print(f"later sessions: sealed {sealed_digest}")
    return 0


def _fetch_check(prereg, cache: Path, research: Path) -> int:
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import PinnedReader
    from trada.data.bars import History
    from trada.data.calendar import load_calendar
    from trada_fetch.acceptance import FieldDoc, run_acceptance
    import trada.data
    calendar = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    reader = PinnedReader(cache, prereg.data_source)
    bars = {s: reader.bars(s) for s in reader.symbols()}
    dividends, splits, terminations = {}, {}, {}
    for s in reader.symbols():
        d, sp, t = reader.events(s)
        dividends[s], splits[s] = d, sp
        if t:
            terminations[s] = t[0]
    start = min((b[0].day for b in bars.values() if b), default=calendar.start)
    end = max((b[-1].day for b in bars.values() if b), default=calendar.end)
    history = History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                      splits=splits, terminations=terminations)
    fd = prereg.field_definitions
    doc = FieldDoc(fd["open"], fd["close"], fd["close_accepted_forms"][0], fd["volume"],
                   prereg.fees.document_sha256, "2026-12-08")
    report, sealed = run_acceptance(history, prereg.quality, required_start=start, required_end=end,
                                    field_doc=doc, field_definitions=fd)
    acceptance_dir = research / "acceptance" / "current"
    acceptance_dir.mkdir(parents=True, exist_ok=True)
    (acceptance_dir / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
    ledger = _ledger(research)
    ledger.append("acceptance_report", {"digest": hash_canonical(report)})
    if sealed:
        sealed_dir = research / "sealed"
        sealed_dir.mkdir(parents=True, exist_ok=True)
        digest = report["sealed_digest"]
        (sealed_dir / f"acceptance-{digest.split(':')[-1][:12]}.json").write_text(
            canonical_dumps(sealed), encoding="utf-8")
        ledger.append("sealed_detail", {"digest": digest})
    print(f"fetch check: acceptance report written ({report['visible_count']} visible issues)")
    print("later sessions: sealed " + report["sealed_digest"])
    return 0


def _fetch_snapshot(prereg, cache: Path, research: Path) -> int:
    from trada.data.cache import read_current
    import trada.data
    gen_id = read_current(cache, prereg.data_source)
    gen = cache / "v1" / prereg.data_source / "generations" / gen_id
    snap = research / "snapshots" / gen_id
    if snap.exists():
        print(f"refused: snapshot {gen_id} already exists")
        return 64
    snap.mkdir(parents=True)
    shutil.copytree(gen / "bars", snap / "bars")
    shutil.copytree(gen / "events", snap / "events")
    shutil.copy(gen / "manifest.json", snap / "manifest.json")
    shutil.copy(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json",
                snap / "calendar.json")
    for path in snap.rglob("*"):
        if path.is_file():
            path.chmod(0o444)
    ledger = _ledger(research)
    ledger.append("fetch", {"snapshot": gen_id})
    print(f"fetch snapshot: {gen_id} copied to the research folder (read-only)")
    print("the owner accepts the snapshot digest as a vintage (commit 4)")
    return 0


def main(command: str, *, source: str = "eodhd", opener=None, source_obj=None,
         start: date | None = None, end: date | None = None) -> int:
    if not os.environ.get("TRADA_RESEARCH_DIR"):
        print("refused: TRADA_RESEARCH_DIR is required")
        return 64
    if not os.environ.get("TRADA_CACHE_DIR"):
        print("refused: TRADA_CACHE_DIR is required")
        return 64
    research, prereg_dir, cache = _dirs()
    missing = _prerequisites(research, prereg_dir)
    if missing:
        for item in missing:
            print(f"refused: {item}")
        return 64
    from trada.prereg import load_registration
    prereg = load_registration(prereg_dir / "base-trend-001.toml")
    if source_obj is None:
        if source != "eodhd":
            print(f"refused: unknown source {source!r}")
            return 64
        source_obj = EodhdSource(opener)
    try:
        if command == "bars":
            return _fetch_bars(source_obj, prereg, cache, research,
                               start or prereg.history_start, end or prereg.history_end)
        if command == "check":
            return _fetch_check(prereg, cache, research)
        if command == "snapshot":
            return _fetch_snapshot(prereg, cache, research)
    except SourceError as exc:
        print(f"refused: {exc}")
        return 64
    print(f"refused: unknown fetch command {command!r}")
    return 64
