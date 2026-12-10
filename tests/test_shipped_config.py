"""The shipped config files load.

In the image, ``config/`` exists only through a mount. This test must fail, not
skip, when the folder is missing.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from trada.config import load_config, load_limits
from trada.models import Mode

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"


def test_config_folder_exists():
    assert (CONFIG_DIR / "trada.toml").is_file(), f"missing {CONFIG_DIR / 'trada.toml'}"
    assert (CONFIG_DIR / "limits.toml").is_file(), f"missing {CONFIG_DIR / 'limits.toml'}"


def test_shipped_files_load():
    cfg = load_config(CONFIG_DIR / "trada.toml")
    limits, _ = load_limits(cfg.limits_path)
    assert cfg.mode is Mode.PAPER
    assert cfg.broker.kind == "simulated"
    assert cfg.broker.simulated is not None and cfg.broker.simulated.fixed_now is None
    assert cfg.certificate.max_age_days <= 90
    assert limits.allowed_symbols == ("SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD")
    assert limits.allowed_order_types == ("market",)
    assert limits.max_gross_exposure <= Decimal(1)
    assert limits.max_order_notional == Decimal("25000.00")
    assert limits.max_price_deviation == Decimal("0.01")
    assert limits.buy_reserve == Decimal("0.05")
