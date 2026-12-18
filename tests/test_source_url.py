"""The independent source URL of a resolution: validation, snapshot and guard."""

import pytest

import trada_fetch
from trada.clock import SystemClock
from trada.research.ledger import Ledger

from tests.support.fetch_env import (
    _append,
    _authorize,
    _confirmation_toml,
    _guarded,
    _issuer_copy,
    _refused_records,
    _setup_flag,
    _snapshot,
)


@pytest.mark.parametrize("reference", [
    "Source: https://eodhd.com/api/eod/SPY",
    "https://www.eodhd.com/api/eod/SPY",
    "https://sub.eodhd.com/api/eod/SPY",
])
def test_vendor_or_multi_url_source_is_refused(tmp_path, monkeypatch, reference):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"{reference} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_fee_address_with_another_hash_is_refused(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    assert sha != p.fees.document_sha256
    # The actual fee-document URL (a literal public address), with a different valid
    # copy hash: still refused. A literal, not a new constant, so it runs on old heads.
    fee_url = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"{fee_url} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_issuer_host_passes_both_gates(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_guard_refuses_a_vendor_source_after_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
    _append(repo, _confirmation_toml(rd, repd, independent_source=good))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    # Rewrite the committed confirmation's structured source_url to the vendor's own
    # address. The guard re-verifies confirmations on the snapshot history and refuses it.
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(
        'source_url = "https://issuer.example/notice"',
        'source_url = "https://eodhd.com/api/eod/SPY"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def _old_form(record_digest, replacement_digest, independent_source, reviewer="qa", author="irbux"):
    # The pre-X1 free-text form: no structured source_url field.
    lines = ['\n[[entry]]', 'kind = "confirm_reported_value"', f'record_digest = "{record_digest}"',
             f'independent_source = "{independent_source}"', f'reviewer = "{reviewer}"',
             f'replacement_digest = "{replacement_digest}"', f'author = "{author}"']
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("citation", [
    "[EODHD](https://eodhd.com)",   # the reviewer's Markdown link
    "(https://eodhd.com)",          # the SME's parenthesis
    "https://eodhd.com,",           # the SME's comma
])
def test_formatted_vendor_citation_in_old_form_is_refused(tmp_path, monkeypatch, citation):
    # On 62f873b the free-text scan reads a corrupted host and clears the flag; the
    # structured form refuses the old free-text citation (no source_url).
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _old_form(rd, repd, f"{citation} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


@pytest.mark.parametrize("url", [
    "https://eodhd.com",
    "https://www.eodhd.com/x",
    "https://EODHD.com",
    "[EODHD](https://eodhd.com)",
    "(https://eodhd.com)",
    "https://eodhd.com,",
])
def test_structured_vendor_source_url_is_refused(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_issuer_source_url_passes_both_gates(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_old_free_text_form_without_source_url_is_refused(tmp_path, monkeypatch):
    # A valid issuer citation in the old free-text form, with no source_url, is refused.
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _old_form(rd, repd, f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_guard_refuses_a_structured_vendor_source_url(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good_url = "https://issuer.example/notice"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=good_url))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    # Swap the structured source_url to the vendor's own host; the guard re-verifies.
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"',
                                           'source_url = "https://eodhd.com"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


@pytest.mark.parametrize("url", [
    "https://eodhd.com", "https://www.eodhd.com/x", "https://EODHD.com",
    "[EODHD](https://eodhd.com)", "(https://eodhd.com)", "https://eodhd.com,",
    "https://user@eodhd.com", "http://issuer.example/x", "https://issuer.example /x",
    "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf", "",
])
def test_validate_source_url_refuses_bad(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


def test_validate_source_url_accepts_an_issuer_host():
    from trada_fetch.source_url import validate_source_url
    host = validate_source_url("https://issuer.example/notice", vendor_hosts=("eodhd.com",),
                               fee_host="files.alpaca.markets")
    assert host == "issuer.example"


@pytest.mark.parametrize("url", [
    "https://eodhd.com./x",
    "https://www.eodhd.com./x",
    "https://.eodhd.com/x",
    "https://127.0.0.1/x",
    "https://eodhd..com/x",
    "https://-eodhd.com/x",
    "https://eodhd-.com/x",
])
def test_validate_source_url_refuses_dot_hyphen_and_ip_hosts(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://eodhd.com./x",
    "https://www.eodhd.com./x",
    "https://.eodhd.com/x",
    "https://127.0.0.1/x",
])
def test_trailing_dot_and_ip_source_url_is_refused_at_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_trailing_dot_vendor_source_url_is_refused_at_the_guard(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good_url = "https://issuer.example/notice"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=good_url))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"',
                                           'source_url = "https://eodhd.com./x"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def test_issuer_source_url_passes_the_guard(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)


@pytest.mark.parametrize("url", [
    "https://issuer.example:abc/notice",
    "https://issuer.example:65536/notice",
    "https://issuer.example:99999/notice",
    "https://issuer.example:-1/notice",
    "https://issuer.example:0x10/notice",
])
def test_validate_source_url_refuses_a_bad_port(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://2130706433/notice",
    "https://0x7f.1/notice",
    "https://127.1/notice",
    "https://0x7f000001/notice",
    "https://issuer.123/notice",
    "https://issuer.0x1/notice",
])
def test_validate_source_url_refuses_numeric_host_forms(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://issuer.example:443/notice",
    "https://issuer.example/notice",
])
def test_validate_source_url_accepts_explicit_port_and_ordinary_host(url):
    from trada_fetch.source_url import validate_source_url
    host = validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")
    assert host == "issuer.example"


@pytest.mark.parametrize("url", [
    "https://issuer.example:abc/notice",
    "https://issuer.example:65536/notice",
    "https://2130706433/notice",
    "https://0x7f.1/notice",
    "https://127.1/notice",
    "https://0x7f000001/notice",
])
def test_bad_port_and_numeric_source_url_is_refused_at_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


@pytest.mark.parametrize("url", [
    "https://issuer.example:65536/notice",
    "https://2130706433/notice",
    "https://127.1/notice",
])
def test_bad_port_and_numeric_source_url_is_refused_at_the_guard(tmp_path, monkeypatch, capsys, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good_url = "https://issuer.example/notice"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=good_url))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"', f'source_url = "{url}"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    new = ledger.records()[n:]
    refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
    starts = [r for r in new if r["type"] in ("run_started", "run_completed")]
    assert len(refused) == 1 and not starts


@pytest.mark.parametrize("url", [
    "https://issuer.example:443/notice",
    "https://issuer.example/notice",
])
def test_issuer_source_url_with_port_passes_the_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_issuer_source_url_with_port_passes_the_guard(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example:443/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)
