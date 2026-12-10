"""PR B: confirmations are the only resolution PR B applies (addendum items 7, 13).

A confirm_reported_value clears one existing check-3 flag. It needs the symbol-aware
affected-record digest, the replacement digest of the unchanged record, an independent
source with a verified saved copy and a real date, and a reviewer who is not the author.
It changes no data. A mismatch leaves the flag blocking. Any other kind stops the check.
"""

from __future__ import annotations

import csv
import hashlib
import os
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.bars import regular_bar
from tests.test_review_round5_research import _fetch_env, _field_evidence, _SyntheticSource

SPIKE_DAY = date(2006, 1, 10)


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


def test_confirmation_clears_the_flag_and_changes_no_data(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    # The confirmation changes no price: the flagged bar keeps its reported close.
    with (research / "snapshots" / "vintage-1" / "bars" / "SPY.csv").open(newline="") as h:
        rows = {r["date"]: r for r in csv.DictReader(h)}
    assert D(rows[SPIKE_DAY.isoformat()]["close"]) == close


@pytest.mark.parametrize("bad", ["record", "replacement", "vendor", "author", "missing_copy", "no_address"])
def test_invalid_confirmation_leaves_the_flag_blocking(tmp_path, monkeypatch, capsys, bad):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
    if bad == "record":
        text = _confirmation_toml("sha256:wrong", repd, independent_source=good)
    elif bad == "replacement":
        text = _confirmation_toml(rd, "sha256:wrong", independent_source=good)
    elif bad == "vendor":
        text = _confirmation_toml(rd, repd, independent_source="vendor")
    elif bad == "no_address":
        text = _confirmation_toml(rd, repd, independent_source=f"2026-12-08 sha256:{sha}")
    elif bad == "missing_copy":
        text = _confirmation_toml(rd, repd, independent_source=f"https://issuer.example 2026-12-08 sha256:{'f' * 64}")
    else:  # author == reviewer
        text = _confirmation_toml(rd, repd, independent_source=good, reviewer="irbux", author="irbux")
    _append(repo, text)
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_other_resolution_kind_stops_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                                     kind="correct_fact"))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64