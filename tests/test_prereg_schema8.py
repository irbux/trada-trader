"""Schema-8 loader and check_lineage: tests 1 to 6 of draft 3.4 (trada-0004)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from trada.prereg import (PreregError, check_lineage, load_registration)
from trada.research.guard import settings_digest

REPO = Path(__file__).resolve().parent.parent
PREREG = REPO / "prereg"
BT1 = PREREG / "base-trend-001.toml"
BT2 = PREREG / "base-trend-002.toml"
D = Decimal

# The 21 tables that are equal to base-trend-001 (draft 1.1, note 4).
UNCHANGED_TABLES = (
    "strategy", "universe", "calendar", "history", "schedule", "execution", "sizing",
    "costs", "fees", "account", "limits", "kill", "corporate_actions", "data_quality",
    "resolutions", "grid", "selection", "paper", "walk_forward", "benchmark", "metrics",
)


@pytest.fixture(scope="module")
def prereg1():
    return load_registration(BT1)


@pytest.fixture(scope="module")
def prereg2():
    return load_registration(BT2)


def _copy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "copy.toml"
    path.write_text(text)
    return path


def test_1_shipped_base_trend_002_loads(prereg2):
    assert prereg2.id == "base-trend-002"
    assert prereg2.schema == "trada/prereg/8"
    assert prereg2.trials == 6
    assert prereg2.prior_trials == 6
    assert prereg2.cumulative_trials == 12
    assert prereg2.predecessors == ("eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1",)
    acc = prereg2.acceptance
    assert acc is not None and len(acc) == 12
    assert acc["fixed_close_symbol"] == "EEM"
    assert acc["fixed_close_session"] == "2008-10-28"
    assert acc["fixed_close_usd"] == D("23.34")
    assert acc["second_source"] == "kibot_unadjusted_daily"
    assert acc["second_source_fields"] == ("open", "close")
    assert acc["gross_error_limit_bps"] == D("100")
    assert acc["second_source_scope"] == "every_vendor_bar_in_the_vintage"
    assert acc["missing_second_source_bar"] == "flag_open_and_close_each_requires_confirm_reported_value"
    check_lineage(prereg2, PREREG)


def test_2_trial_count_and_lineage_refusals(tmp_path):
    text = BT2.read_text()
    for bad_cumulative in ("6", "11"):
        bad = text.replace("cumulative_trials = 12", f"cumulative_trials = {bad_cumulative}", 1)
        with pytest.raises(PreregError, match="cumulative_trials"):
            load_registration(_copy(tmp_path, bad))
    bad_prior = text.replace("prior_trials = 6", "prior_trials = 0", 1)
    with pytest.raises(PreregError, match="cumulative_trials"):
        load_registration(_copy(tmp_path, bad_prior))
    wrong_predecessor = text.replace(
        "eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1", "0" * 64, 1)
    p = load_registration(_copy(tmp_path, wrong_predecessor))
    with pytest.raises(PreregError, match="predecessor SHA-256"):
        check_lineage(p, PREREG)


BT1_HASH = "eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1"


def _lineage_table(text: str) -> str:
    start = text.index("[lineage]")
    return text[start:text.index("\n[", start + 1) + 1]


def test_2b_copied_predecessor_lineage_table_is_refused(tmp_path):
    """A successor that keeps the [lineage] table of base-trend-001 (0 predecessors,
    0 inherited, 6 cumulative) must not load as a first registration."""
    text = BT2.read_text()
    copied = text.replace(_lineage_table(text), _lineage_table(BT1.read_text()), 1)
    assert "predecessors = []" in copied and "cumulative_trials = 6" in copied
    with pytest.raises(PreregError, match="must name exactly 1 predecessor"):
        p = load_registration(_copy(tmp_path, copied))
        check_lineage(p, PREREG)


def test_2c_correct_hash_with_wrong_inherited_count_is_refused(tmp_path):
    """The right predecessor SHA-256 with 5 inherited and 11 cumulative trials passes
    the loader sum and must reach the count check of check_lineage."""
    text = BT2.read_text()
    bad = text.replace("prior_trials = 6", "prior_trials = 5", 1).replace(
        "cumulative_trials = 12", "cumulative_trials = 11", 1)
    p = load_registration(_copy(tmp_path, bad))
    assert p.predecessors == (BT1_HASH,) and p.prior_trials == 5 and p.cumulative_trials == 11
    with pytest.raises(PreregError, match=r"prior_trials 5 differs from the cumulative_trials 6 "
                                          r"of the predecessor base-trend-001\.toml"):
        check_lineage(p, PREREG)


def test_2d_lineage_first_registration_and_ambiguous_predecessor(tmp_path, prereg1):
    # base-trend-001 stays a valid first registration.
    check_lineage(prereg1, PREREG)
    # A schema-8 registration with 2 predecessors is refused by the loader.
    text = BT2.read_text()
    two = text.replace(f'predecessors = ["{BT1_HASH}"]', f'predecessors = ["{BT1_HASH}", "{"0" * 64}"]', 1)
    with pytest.raises(PreregError, match="must name exactly 1 predecessor"):
        load_registration(_copy(tmp_path, two))
    # A second file with the predecessor bytes makes the predecessor ambiguous.
    folder = tmp_path / "prereg"
    folder.mkdir()
    for name in ("base-trend-001.toml", "base-trend-002.toml"):
        (folder / name).write_bytes((PREREG / name).read_bytes())
    (folder / "old-draft.toml").write_bytes(BT1.read_bytes())
    p2 = load_registration(folder / "base-trend-002.toml")
    with pytest.raises(PreregError, match="2 files .* have the predecessor SHA-256"):
        check_lineage(p2, folder)
    # A first registration that claims inherited trials with no predecessor is refused.
    first = BT1.read_text().replace("prior_trials = 0", "prior_trials = 6", 1).replace(
        "cumulative_trials = 6", "cumulative_trials = 12", 1)
    p1 = load_registration(_copy(tmp_path, first))
    with pytest.raises(PreregError, match="must be 0 for a first registration"):
        check_lineage(p1, PREREG)


def test_3_schema_key_sets(tmp_path):
    text = BT2.read_text()
    header = "[data.field_definitions]\n"
    with pytest.raises(PreregError, match="unknown key"):
        load_registration(_copy(tmp_path, text.replace(header, header + 'close_form = "official"\n', 1)))
    with pytest.raises(PreregError, match="unknown key"):
        load_registration(_copy(tmp_path, text.replace(header, header + 'close_accepted_forms = ["official"]\n', 1)))
    without_acceptance = text.split("[data.acceptance]")[0]
    with pytest.raises(PreregError, match="missing key"):
        load_registration(_copy(tmp_path, without_acceptance))
    acceptance_block = "[data.acceptance]" + text.split("[data.acceptance]")[1]
    with pytest.raises(PreregError, match="unknown key"):
        load_registration(_copy(tmp_path, BT1.read_text() + "\n" + acceptance_block))


# Each case names the field and the specific check, so a refusal for another
# reason (for example an unknown schema) does not pass (review of PR #10).
_SESSION = r"data\.acceptance\.fixed_close_session must be"
_FIELDS = r"data\.acceptance\.second_source_fields must hold exactly 1 open and 1 close"


@pytest.mark.parametrize("old,new,error", [
    ('gross_error_limit_bps = "100"', 'gross_error_limit_bps = "abc"',
     r"data\.acceptance\.gross_error_limit_bps: not a decimal"),
    ('gross_error_limit_bps = "100"', 'gross_error_limit_bps = "0"',
     r"data\.acceptance\.gross_error_limit_bps must be a positive decimal"),
    ('fixed_close_usd = "23.34"', 'fixed_close_usd = "0"',
     r"data\.acceptance\.fixed_close_usd must be a positive decimal"),
    ('fixed_close_session = "2008-10-28"', 'fixed_close_session = "2008-10-26"',
     _SESSION + " a session of the registered calendar"),
    ('fixed_close_session = "2008-10-28"', 'fixed_close_session = "2026-12-07"',
     _SESSION + " inside the history range"),
    ('fixed_close_symbol = "EEM"', 'fixed_close_symbol = "QQQ"',
     r"data\.acceptance\.fixed_close_symbol must be a symbol of the universe"),
    ('second_source_fields = ["open", "close"]', 'second_source_fields = ["open", "open"]', _FIELDS),
    ('second_source_fields = ["open", "close"]', 'second_source_fields = ["close"]', _FIELDS),
    ('second_source_fields = ["open", "close"]', 'second_source_fields = ["open", "high"]', _FIELDS),
    ('second_source = "kibot_unadjusted_daily"', 'second_source = "tiingo_daily"',
     r"data\.acceptance\.second_source must hold the shipped value"),
    ('second_source_scope = "every_vendor_bar_in_the_vintage"', 'second_source_scope = "regular_bars_only"',
     r"data\.acceptance\.second_source_scope must hold the shipped value"),
])
def test_4_acceptance_value_checks(tmp_path, old, new, error):
    text = BT2.read_text()
    assert old in text
    with pytest.raises(PreregError, match=error):
        load_registration(_copy(tmp_path, text.replace(old, new, 1)))


def test_5_unchanged_tables_and_settings_digest(prereg1, prereg2):
    assert prereg1.schema == "trada/prereg/7"
    assert prereg1.acceptance is None
    for table in UNCHANGED_TABLES:
        assert prereg1.raw[table] == prereg2.raw[table], table
    assert settings_digest(prereg1) == settings_digest(prereg2)


def test_6_base_trend_001_files_keep_their_hashes():
    expected = {
        "base-trend-001.toml": "eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1",
        "base-trend-001.evidence.md": "172d2d9200f94c76fd46b193991664f1c99f9d11d73d08d2629772210c60857e",
        "base-trend-001.resolutions.toml": "b5d5324b9280173599072114f3c934762347f82836ea95770202f82855ee92ea",
        "base-trend-001.approval.toml": "eec2e26e221f26e45954e0281944d6138bf425c0b36048a37eb017071d0674e8",
        "base-trend-001.build.toml": "0a55a8e3d46c0dde871aae69ebe765aed7579928d12177c550b14b234a8a8163",
    }
    from trada.canonical import sha256_hex
    for name, digest in expected.items():
        assert sha256_hex((PREREG / name).read_bytes()) == digest, name
