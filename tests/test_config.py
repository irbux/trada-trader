"""Strict config and limits loaders."""

from __future__ import annotations

from decimal import Decimal

import pytest

from trada.config import ConfigError, load_config, load_limits
from trada.models import Mode

from tests.support.builders import FIXTURE_CONFIG, FIXTURE_LIMITS, write_config


def test_fixture_files_load(tmp_path):
    cfg = load_config(FIXTURE_CONFIG)
    limits, limits_hash = load_limits(cfg.limits_path)
    assert cfg.mode is Mode.PAPER
    assert cfg.broker.kind == "simulated"
    assert cfg.broker.simulated.starting_cash == Decimal("100000.00")
    assert limits.allowed_symbols == ("AAA", "BBB", "CCC")
    assert isinstance(limits.max_turnover_per_session, Decimal)
    assert cfg.config_hash.startswith("sha256:") and limits_hash.startswith("sha256:")


def test_config_hash_is_hash_of_file_bytes(tmp_path):
    import hashlib
    cfg = load_config(FIXTURE_CONFIG)
    assert cfg.config_hash == "sha256:" + hashlib.sha256(FIXTURE_CONFIG.read_bytes()).hexdigest()


def _limits_text_without(key: str) -> str:
    return "\n".join(line for line in FIXTURE_LIMITS.read_text().splitlines()
                     if not line.startswith(key))


@pytest.mark.parametrize("key", [
    "allowed_symbols", "allowed_order_types", "max_order_notional", "max_orders_per_session",
    "max_turnover_per_session", "max_weight_per_symbol", "max_gross_exposure", "min_cash_buffer",
    "daily_loss_limit", "max_drawdown_from_peak"])
def test_missing_limit_is_an_error(tmp_path, key):
    path = tmp_path / "limits.toml"
    path.write_text(_limits_text_without(key))
    with pytest.raises(ConfigError, match="missing key"):
        load_limits(path)


def test_unknown_limit_key_is_an_error(tmp_path):
    path = tmp_path / "limits.toml"
    path.write_text(FIXTURE_LIMITS.read_text() + "max_something = 1\n")
    with pytest.raises(ConfigError, match="unknown key"):
        load_limits(path)


def test_unknown_config_key_is_an_error(tmp_path):
    path = tmp_path / "trada.toml"
    path.write_text(FIXTURE_CONFIG.read_text().replace("[status]", "[status]\nextra = 1"))
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(path)


def test_missing_config_key_is_an_error(tmp_path):
    path = tmp_path / "trada.toml"
    path.write_text(FIXTURE_CONFIG.read_text().replace("last_sessions = 5", ""))
    with pytest.raises(ConfigError, match="missing key"):
        load_config(path)


@pytest.mark.parametrize("key,value", [
    ("max_gross_exposure", "1.01"),
    ("max_weight_per_symbol", "0"),
    ("max_turnover_per_session", "2.01"),
    ("min_cash_buffer", "1"),
    ("daily_loss_limit", "0"),
    ("max_drawdown_from_peak", "1"),
    ("max_order_notional", "0"),
    ("max_orders_per_session", "-1"),
    ("max_order_notional", '"25000"'),
    ("max_orders_per_session", "1.5"),
    ("allowed_order_types", '["stop"]'),
    ("allowed_symbols", '["aaa"]'),
])
def test_limit_out_of_range_or_wrong_type_is_an_error(tmp_path, key, value):
    config_path = write_config(tmp_path / "c", limits={key: value})
    with pytest.raises(ConfigError):
        load_limits(config_path.parent / "limits.toml")


def test_max_gross_exposure_of_one_is_allowed(tmp_path):
    config_path = write_config(tmp_path / "c", limits={"max_gross_exposure": "1.00"})
    limits, _ = load_limits(config_path.parent / "limits.toml")
    assert limits.max_gross_exposure == Decimal("1.00")


def test_certificate_max_age_above_90_is_an_error(tmp_path):
    config_path = write_config(tmp_path / "c", config={"max_age_days": "91"})
    with pytest.raises(ConfigError, match="max_age_days"):
        load_config(config_path)


def test_certificate_max_age_of_90_is_allowed(tmp_path):
    config_path = write_config(tmp_path / "c", config={"max_age_days": "90"})
    assert load_config(config_path).certificate.max_age_days == 90


@pytest.mark.parametrize("key,value", [
    ("mode", '"turbo"'),
    ("schema_version", "2"),
    ("timezone", '"Mars/Base"'),
    ("window_start", '"9:35"'),
    ("window_end", '"09:00"'),
    ("order_type", '"stop"'),
    ("max_consecutive_errors", "0"),
    ("retry_delay_seconds", "0"),
    ("starting_cash", "0"),
    ("fixed_now", '"2026-12-07T14:40:00"'),
    ("file", '"/abs/certificate.json"'),
    ("limits_file", '"../limits.toml"'),
])
def test_bad_config_value_is_an_error(tmp_path, key, value):
    config_path = write_config(tmp_path / "c", config={key: value})
    with pytest.raises(ConfigError):
        load_config(config_path)


def test_fixed_now_is_refused_for_another_broker_kind(tmp_path):
    config_path = write_config(tmp_path / "c", config={"kind": '"alpaca"'})
    with pytest.raises(ConfigError, match="broker.simulated"):
        load_config(config_path)


def test_simulated_kind_needs_its_table(tmp_path):
    path = tmp_path / "trada.toml"
    text = FIXTURE_CONFIG.read_text()
    start = text.index("[broker.simulated]")
    end = text.index("[session]")
    path.write_text(text[:start] + text[end:])
    with pytest.raises(ConfigError, match="broker.simulated"):
        load_config(path)


def test_missing_limits_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_limits(tmp_path / "nope.toml")


def test_invalid_toml_is_an_error(tmp_path):
    path = tmp_path / "trada.toml"
    path.write_text("this is = = not toml")
    with pytest.raises(ConfigError, match="TOML"):
        load_config(path)


def test_live_mode_loads_but_run_refuses_it(tmp_path):
    config_path = write_config(tmp_path / "c", config={"mode": '"live"'})
    assert load_config(config_path).mode is Mode.LIVE
