"""Strict loaders for the pre-registration files (design A.10, C.2).

An unknown key, a missing key or a wrong type is an error (T61). The loader
computes the SHA-256 of each file, checks the grid and the fold dates against
the versioned calendar (T24), and compares the registered limits and sizing to
the loaded config. It never reads the network.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import trada.data
from trada.canonical import sha256_hex
from trada.data.calendar import CalendarError, ExchangeCalendar, compute_folds, load_calendar
from trada.data.quality import QualityThresholds, Resolution

REGISTRATION_SCHEMA = "trada/prereg/7"
REGISTRATION_SCHEMA_8 = "trada/prereg/8"
APPROVAL_SCHEMA = "trada/prereg-approval/1"
RESOLUTIONS_SCHEMA = "trada/prereg-resolutions/1"


class PreregError(ValueError):
    """A registration file is not valid or does not match the calendar/config."""


# A registration id is lower-case letters and digits in groups joined by 1 hyphen. It
# names the 6 files of the registration, so it must hold no path separator (draft 3.2).
_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class RegistrationPaths:
    """The 6 files of one registration in its folder (design A.10, draft 3.2)."""
    registration: Path
    evidence: Path
    resolutions: Path
    approval: Path
    build: Path
    vintages: Path


def registration_paths(prereg_dir: str | Path, registration_id: str) -> RegistrationPaths:
    """Return the 6 paths ``<id>.toml``, ``.evidence.md``, ``.resolutions.toml``,
    ``.approval.toml``, ``.build.toml`` and ``.vintages.toml``. The code has no default
    id: an id that is missing, or that is not lower-case letters, digits and hyphens, is
    refused (draft 3.2)."""
    if not isinstance(registration_id, str) or not _ID_RE.fullmatch(registration_id):
        raise PreregError(f"the registration id {registration_id!r} must be lower-case letters, "
                          "digits and hyphens")
    d = Path(prereg_dir)
    return RegistrationPaths(d / f"{registration_id}.toml", d / f"{registration_id}.evidence.md",
                             d / f"{registration_id}.resolutions.toml",
                             d / f"{registration_id}.approval.toml",
                             d / f"{registration_id}.build.toml",
                             d / f"{registration_id}.vintages.toml")


def check_registration_file_name(path: str | Path, prereg: "Prereg") -> None:
    """The file stem of a selected registration must equal its ``id`` (draft 3.2, test 10)."""
    if Path(path).name != f"{prereg.id}.toml":
        raise PreregError(f"the registration file {Path(path).name} does not carry its id "
                          f"{prereg.id!r} as its name")


def check_registration_names(prereg: "Prereg", **files: Any) -> None:
    """The key ``registration`` of each other file equals ``prereg.id`` (draft 3.1). With
    2 registrations in one folder, a file of another registration under this name is
    refused. Pass each loaded file by its kind; None is skipped."""
    for kind, loaded in files.items():
        if loaded is None:
            continue
        if loaded.registration != prereg.id:
            raise PreregError(f"the {kind} file names the registration {loaded.registration!r}, "
                              f"not {prereg.id!r}")


# Type codes: str, int, dec (decimal string), bool, str_list, int_list, pair_list.
_REG_SCHEMA: dict[str, Any] = {
    "schema": "str", "id": "str", "created": "str",
    "lineage": {"predecessors": "str_list", "prior_trials": "int", "dropped_variants": "str_list",
                "cumulative_trials": "int", "successor_count": "str",
                "repeat_run_of_identical_variant": "str", "attempts": "str"},
    "strategy": {"name": "str", "version": "int", "trend_filter": "str", "weighting": "str",
                 "tie_break": "str", "cash_return": "str"},
    "universe": {"symbols": "str_list", "as_of": "str", "selection": "str", "breadth": "str",
                 "missing_fund": "str", "roster": "str", "inception": "str", "later_survival": "str",
                 "terminated_fund": "str", "benchmark": "str", "risk_free_proxy": "str"},
    "calendar": {"name": "str", "version": "int", "sha256": "str"},
    "history": {"start": "str", "end": "str"},
    "schedule": {k: "str" for k in (
        "decision", "execution", "submission", "order_type", "time_in_force", "session",
        "fresh_book", "parameter_change")},
    "execution": {**{k: "str" for k in (
        "plan", "order_quantity", "quantity", "plan_check", "plan_identity", "buy_funding",
        "same_session_sell_proceeds", "spendable_cash", "funding_rule", "funding_rule_sale_credit",
        "funding_rule_scope", "funding_rule_marks_in_paper", "queued_order_reservation",
        "funding_reconciliation", "funding_reconciliation_scope", "sell_only_session",
        "funding_failure_history", "funding_failure_training", "funding_failure_certificate",
        "funding_failure_paper", "after_the_fact", "cash_buffer_breach", "cash_cut", "failed_check",
        "mark_before_submission", "valid_close", "stale_mark", "stale_mark_actions", "stale_mark_use",
        "stale_mark_effect", "fill", "fill_event", "fill_quantity", "no_fill", "unfilled_order",
        "intraday_timing_evidence", "queued_intent", "paper_start_window", "paper_submission_cutoff",
        "paper_dispatch", "paper_prices", "paper_preflight", "paper_cutoff_missed",
        "paper_cutoff_while_sending", "paper_session_not_started", "paper_capability_check",
        "paper_capability_failed_or_inconclusive", "paper_capability_book", "other_execution_schedule",
        "closing_check", "clean_credit", "pending_session", "final_step")},
        "orders_per_symbol": "int", "paper_capability_needs": "str_list"},
    "sizing": {"headroom": "dec", "rebalance_band": "dec", "share_mode": "str", "quantity_step": "dec",
               "min_order_notional_usd": "dec", "mandatory": "str_list",
               **{k: "str" for k in (
                   "symbol_not_tradable_in_mode", "blocked_symbol_target", "no_redistribution",
                   "blocked_whole_part_sale", "blocked_sale_credit", "irrelevant_block",
                   "sub_dollar_flatten", "blocked_symbol_position", "blocked_sale",
                   "missing_asset_details", "registration_check", "tradable_assumption_in_history",
                   "min_order_exception", "band_basis", "mandatory_sale_trigger",
                   "mandatory_sale_size", "order_tie_break")}},
    "costs": {"half_spread_bps": "dec", "slippage_bps": "dec", "commission_usd": "dec"},
    "fees": {"schedule": "str", "schedule_revised": "str", "document_sha256": "str",
             "sec_sell_rate": "dec", "taf_per_share_sell": "dec", "cat_per_share": "dec",
             "rounding": "str", "stress": "str"},
    "account": {"broker": "str", "long_only": "bool", "borrowing": "str", "short_positions": "str",
                "margin_multiplier": "int", "initial_equity_usd": "dec", "other_mode_or_capital": "str"},
    "limits": {"allowed_order_types": "str_list", "max_order_notional": "dec",
               "max_orders_per_session": "int", "max_turnover_per_session": "dec",
               "max_weight_per_symbol": "dec", "max_gross_exposure": "dec", "min_cash_buffer": "dec",
               "daily_loss_limit": "dec", "max_drawdown_from_peak": "dec",
               "max_price_deviation": "dec", "buy_reserve": "dec"},
    "kill": {k: "str" for k in ("latch", "after_latch", "peak_update", "comparison",
                                "rejected_plan", "training", "certificate", "record")},
    "corporate_actions": {k: "str" for k in (
        "dividends", "release", "split_factor", "dividend_unit", "coincident_actions", "unresolved",
        "release_order", "cash_in_lieu_release", "known_terms",
        "date_only_notice_on_the_decision_session", "entitlement", "unannounced_split",
        "unannounced_distribution", "stale_close_at_posting", "latched_book", "position_quantity",
        "below_step_residual", "cash_amount_rounding")},
    "data_quality": {"return_flag": "dec", "dividend_flag": "dec", "equal_closes_flag": "int",
                     "split_factor_min": "dec", "split_factor_max": "dec",
                     "adjustment_tolerance_event": "dec", "adjustment_tolerance_year": "dec",
                     "adjustment_tolerance_full": "dec",
                     "invalid_split_factor": "str", "negative_distribution": "str", "volume_use": "str"},
    "resolutions": {"allowed": "str_list", "needs": "str_list", "rule_or_threshold_change": "str"},
    "grid": {"lookback_sessions": "int_list", "top_k": "int_list", "order": "pair_list", "trials": "int"},
    "selection": {"window": "str", "pair": "int_list", "score": "str", "rounding": "str",
                  "tie_break": "str", "zero_variance": "str", "no_eligible_variant": "str",
                  "later_dated_flags": "str"},
    "paper": {"parameters": "str", "valid_until": "str", "binding": "str",
              "certificate_expiry_days": "int", "renewal": "str", "renewal_count": "str",
              "recheck_of_same_unexpired_certificate": "str", "expired_certificate": "str",
              "identity": "str_list", "identity_pinned": "str", "identity_change": "str",
              "prefix_check": "str_list", "historical_correction": "str", "deviation_session": "str",
              "deviation_kill_switch": "str", "deviation_notification": "str",
              "deviation_alert_on_consecutive_session": "int", "deviation_precedence": "str"},
    "walk_forward": {"train_sessions": "int", "gap_sessions": "int", "test_sessions": "int",
                     "step_sessions": "int", "first_train_open": "str", "train_starts": "str_list",
                     "test_starts": "str_list", "last_test_end": "str", "partial_folds": "bool",
                     "oos_book": "str", "stress_pairs": "pair_list",
                     "real_data_before_runner_freeze": "str", "later_folds": "str",
                     "later_history_end": "str", "later_snapshot": "str"},
    "benchmark": {"symbol": "str", "convention": "str", "capital_and_share_mode": "str",
                  "dividends": "str", "limits": "str"},
    "metrics": {"training_sharpe": "str", "oos_sharpe": "str", "missing_shv": "str"},
    "data": {"source": "str", "plan": "str", "terms": "str", "fields": "str", "adjustment": "str",
             "snapshot": "str", "snapshot_loss": "str", "source_switch": "str", "session_source": "str",
             "sealing": "str", "train_only_run": "str",
             "field_definitions": {
                 "open": "str", "close": "str", "close_accepted_forms": "str_list", "close_form": "str",
                 "close_form_r11_paths": "str", "numeric_agreement": "str", "persisted": "str_list",
                 "price_fields": "str", "missing_close": "str", "close_rejected_forms": "str_list",
                 "volume": "str", "volume_scope_note": "str", "bar_classes": "str_list",
                 "regular_bar": "str", "positive_volume_alone": "str", "close_use": "str_list",
                 "verification": "str", "unknown_or_incompatible": "str"}},
}

_APPROVAL_SCHEMA: dict[str, Any] = {
    "schema": "str", "registration": "str", "proposal_commit": "str",
    "registration_sha256": "str", "evidence_sha256": "str", "resolutions_initial_sha256": "str",
    "approved_by": "str", "approved_on": "str", "gate": "str",
}


# Schema 8 is schema 7 without the 3 closing-form keys, with the 4 new field keys
# and with [data.acceptance] (draft 1.1, items 24 to 26). The text keys of the
# acceptance block select behaviour; the loader accepts only the shipped value of
# each, so a present text alone never passes (draft 1.4, loader checks).
_ACCEPTANCE_SCHEMA: dict[str, Any] = {
    "fixed_close_symbol": "str", "fixed_close_session": "str", "fixed_close_usd": "dec",
    "fixed_close_basis": "str", "second_source": "str", "second_source_fields": "str_list",
    "second_source_scope": "str", "missing_second_source_bar": "str",
    "gross_error_limit_bps": "dec", "gross_error_use": "str", "flagged_field": "str",
    "reference_counts": "str",
}

_ACCEPTANCE_VALUES: dict[str, str] = {
    "fixed_close_basis": "as_delivered_or_after_a_correct_fact_correction",
    "second_source": "kibot_unadjusted_daily",
    "second_source_scope": "every_vendor_bar_in_the_vintage",
    "missing_second_source_bar": "flag_open_and_close_each_requires_confirm_reported_value",
    "gross_error_use": "vintage_acceptance_only_establishes_no_trade_convention_and_no_r11_equivalence",
    "flagged_field": "a_measured_price_gap_blocks_until_resolved_by_confirm_reported_value_or_correct_fact",
    "reference_counts": "gld_sponsor_and_bloomberg_quarter_end_agreement_counts_in_the_acceptance_report_for_information_only",
}

_SESSION_EVIDENCE_VALUE = (
    "shown_when_each_open_and_close_of_every_vendor_bar_is_within_the_gross_error_limit_of_the_"
    "second_source_or_is_a_resolved_price_gap_or_is_a_confirmed_missing_second_source_field_a_"
    "source_document_must_show_only_the_field_and_the_share_basis"
)


def _build_schema8() -> dict[str, Any]:
    schema = {k: (dict(v) if isinstance(v, dict) else v) for k, v in _REG_SCHEMA.items()}
    fields = dict(schema["data"]["field_definitions"])
    for key in ("close_accepted_forms", "close_form", "close_form_r11_paths"):
        del fields[key]
    fields.update({k: "str" for k in (
        "close_r11_paths", "trade_convention_of_open_and_close",
        "official_close_in_other_tables", "session_of_open_and_close")})
    data = dict(schema["data"])
    data["field_definitions"] = fields
    data["acceptance"] = _ACCEPTANCE_SCHEMA
    schema["data"] = data
    return schema


_REG_SCHEMA_8: dict[str, Any] = _build_schema8()

# The optional fields of a resolution entry. Schema 7: the split notice of item 17 and the
# close correction of item 20. Schema 8: the binding keys of draft 1.4 and item 27.
_OPTIONAL_KEYS_7 = ("announced_on", "announcement_evidence_kind", "announcement_time", "quoted",
                    "corrected_close", "source_url_2", "independent_source_2", "quoted_2")
_OPTIONAL_KEYS_8 = ("announced_on", "announcement_evidence_kind", "announcement_time",
                    "source_url_2", "independent_source_2", "symbol", "session", "field",
                    "share_multiplier", "quotation_sha256")
_PRICE_KEYS = frozenset({"quoted", "quoted_2", "corrected_close", "corrected_open"})

_ENTRY_SCHEMA: dict[str, Any] = {
    "kind": "str", "record_digest": "str", "independent_source": "str",
    "reviewer": "str", "replacement_digest": "str", "author": "str",
}


def _validate(data: Any, schema: dict[str, Any], where: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise PreregError(f"{where or 'root'}: must be a table")
    out: dict[str, Any] = {}
    for key, spec in schema.items():
        if key not in data:
            raise PreregError(f"missing key: {where}.{key}" if where else f"missing key: {key}")
        value = data[key]
        name = f"{where}.{key}" if where else key
        if isinstance(spec, dict):
            out[key] = _validate(value, spec, name)
        else:
            out[key] = _value(value, spec, name)
    extra = set(data) - set(schema)
    if extra:
        raise PreregError(f"unknown key: {', '.join(sorted((where + '.' + k) if where else k for k in extra))}")
    return out


def _value(value: Any, spec: str, name: str) -> Any:
    if spec == "str":
        if not isinstance(value, str) or not value:
            raise PreregError(f"{name}: must be a non-empty string")
        return value
    if spec == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise PreregError(f"{name}: must be an integer")
        return value
    if spec == "bool":
        if not isinstance(value, bool):
            raise PreregError(f"{name}: must be a boolean")
        return value
    if spec == "dec":
        if not isinstance(value, str):
            raise PreregError(f"{name}: must be a decimal string")
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise PreregError(f"{name}: not a decimal: {value!r}") from exc
        if not result.is_finite():
            raise PreregError(f"{name}: must be finite")
        return result
    if spec == "str_list":
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise PreregError(f"{name}: must be a list of non-empty strings")
        return tuple(value)
    if spec == "int_list":
        if not isinstance(value, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise PreregError(f"{name}: must be a list of integers")
        return tuple(value)
    if spec == "pair_list":
        if not isinstance(value, list):
            raise PreregError(f"{name}: must be a list of pairs")
        out = []
        for pair in value:
            if (not isinstance(pair, list) or len(pair) != 2
                    or not all(isinstance(v, int) and not isinstance(v, bool) for v in pair)):
                raise PreregError(f"{name}: each entry must be a pair of integers")
            out.append((pair[0], pair[1]))
        return tuple(out)
    raise PreregError(f"{name}: unknown type spec {spec!r}")


def _read_toml(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError, RecursionError) as exc:
        raise PreregError(f"{path}: not valid TOML: {exc}") from exc
    return data, sha256_hex(raw)


@dataclass(frozen=True)
class Sizing:
    headroom: Decimal
    rebalance_band: Decimal
    share_mode: str
    quantity_step: Decimal
    min_order_notional_usd: Decimal
    mandatory: tuple[str, ...]

    @property
    def step(self) -> Decimal:
        return self.quantity_step


@dataclass(frozen=True)
class Costs:
    half_spread_bps: Decimal
    slippage_bps: Decimal
    commission_usd: Decimal

    @property
    def per_side(self) -> Decimal:
        return (self.half_spread_bps + self.slippage_bps) / Decimal(10000)


@dataclass(frozen=True)
class Fees:
    sec_sell_rate: Decimal
    taf_per_share_sell: Decimal
    cat_per_share: Decimal
    document_sha256: str
    schedule_revised: str


@dataclass(frozen=True)
class Prereg:
    id: str
    raw: dict[str, Any]
    sha256: str
    symbols: tuple[str, ...]
    benchmark: str
    risk_free_proxy: str
    history_start: date
    history_end: date
    calendar_name: str
    calendar_version: int
    calendar_sha256: str
    sizing: Sizing
    costs: Costs
    fees: Fees
    initial_equity_usd: Decimal
    limits: dict[str, Any]
    grid_order: tuple[tuple[int, int], ...]
    trials: int
    cumulative_trials: int
    quality: QualityThresholds
    walk_forward: dict[str, Any]
    data_source: str
    data_plan: str
    field_definitions: dict[str, Any]
    schema: str
    predecessors: tuple[str, ...]
    prior_trials: int
    acceptance: dict[str, Any] | None

    def variant_params(self, number: int) -> dict[str, int]:
        if not 1 <= number <= len(self.grid_order):
            raise PreregError(f"variant {number} is outside the grid")
        lookback, top_k = self.grid_order[number - 1]
        return {"lookback_sessions": lookback, "top_k": top_k}


def _iso_date(value: Any, where: str) -> date:
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise PreregError(f"{where}: invalid ISO date {value!r}") from exc


def _load_registered_calendar(name: str, version: int, sha256: str) -> ExchangeCalendar:
    path = Path(trada.data.__file__).resolve().parent / "calendars" / f"{name.lower()}-v{version}.json"
    try:
        calendar = load_calendar(path)
    except (OSError, CalendarError) as exc:
        raise PreregError(f"the registered calendar {name} v{version} cannot be loaded: {exc}") from exc
    if calendar.sha256 != sha256:
        raise PreregError("the calendar hash differs from the registration")
    # The file name is found in lower case, so the name and the version inside the file
    # must equal the registration exactly, as check_calendar requires (review of PR #10
    # at 942e982, follow-up: a registered "xnys" must not load the "XNYS" calendar).
    if calendar.name != name or calendar.version != version:
        raise PreregError("the calendar name/version differs from the registration")
    return calendar


def _check_acceptance(v: dict[str, Any], history_start: date, history_end: date) -> None:
    """The loader checks of draft 1.4 for [data.acceptance] under schema 8."""
    acc = v["data"]["acceptance"]
    for key in ("fixed_close_usd", "gross_error_limit_bps"):
        if acc[key] <= 0:
            raise PreregError(f"data.acceptance.{key} must be a positive decimal")
    if acc["fixed_close_symbol"] not in v["universe"]["symbols"]:
        raise PreregError("data.acceptance.fixed_close_symbol must be a symbol of the universe")
    for key, value in _ACCEPTANCE_VALUES.items():
        if acc[key] != value:
            raise PreregError(f"data.acceptance.{key} must hold the shipped value {value!r}")
    if sorted(acc["second_source_fields"]) != ["close", "open"]:
        raise PreregError("data.acceptance.second_source_fields must hold exactly 1 open and 1 close")
    session = _iso_date(acc["fixed_close_session"], "data.acceptance.fixed_close_session")
    if not history_start <= session <= history_end:
        raise PreregError("data.acceptance.fixed_close_session must be inside the history range")
    calendar = _load_registered_calendar(v["calendar"]["name"], v["calendar"]["version"],
                                         v["calendar"]["sha256"])
    if not calendar.is_session_day(session):
        raise PreregError("data.acceptance.fixed_close_session must be a session of the registered calendar")
    if v["data"]["field_definitions"]["session_of_open_and_close"] != _SESSION_EVIDENCE_VALUE:
        raise PreregError("data.field_definitions.session_of_open_and_close must hold the shipped value")


def load_registration(path: str | Path) -> Prereg:
    data, digest = _read_toml(Path(path))
    schema_id = data.get("schema")
    if schema_id == REGISTRATION_SCHEMA:
        schema = _REG_SCHEMA
    elif schema_id == REGISTRATION_SCHEMA_8:
        schema = _REG_SCHEMA_8
    else:
        raise PreregError(f"registration schema must be {REGISTRATION_SCHEMA!r} or {REGISTRATION_SCHEMA_8!r}")
    v = _validate(data, schema, "")
    if not _ID_RE.fullmatch(v["id"]):
        raise PreregError("id must be lower-case letters, digits and hyphens")
    if v["sizing"]["share_mode"] not in ("fractional", "whole"):
        raise PreregError("sizing.share_mode must be 'fractional' or 'whole' (one value, no list)")
    grid = v["grid"]
    order = grid["order"]
    if grid["trials"] != len(order):
        raise PreregError("grid.trials must equal the number of grid entries")
    if v["lineage"]["cumulative_trials"] != v["lineage"]["prior_trials"] + grid["trials"]:
        raise PreregError("cumulative_trials must equal prior_trials + grid.trials (T75)")
    for lookback, top_k in order:
        if lookback not in grid["lookback_sessions"] or top_k not in grid["top_k"]:
            raise PreregError("a grid entry is not in lookback_sessions/top_k")
    q = v["data_quality"]
    quality = QualityThresholds(q["return_flag"], q["dividend_flag"], q["equal_closes_flag"],
                                q["split_factor_min"], q["split_factor_max"],
                                q["adjustment_tolerance_event"], q["adjustment_tolerance_year"],
                                q["adjustment_tolerance_full"])
    s = v["sizing"]
    sizing = Sizing(s["headroom"], s["rebalance_band"], s["share_mode"], s["quantity_step"],
                    s["min_order_notional_usd"], s["mandatory"])
    c = v["costs"]
    costs = Costs(c["half_spread_bps"], c["slippage_bps"], c["commission_usd"])
    f = v["fees"]
    fees = Fees(f["sec_sell_rate"], f["taf_per_share_sell"], f["cat_per_share"],
                f["document_sha256"], f["schedule_revised"])
    history_start = _iso_date(v["history"]["start"], "history.start")
    history_end = _iso_date(v["history"]["end"], "history.end")
    acceptance = None
    if schema_id == REGISTRATION_SCHEMA_8:
        # Schema 8 changes the field definitions of schema 7, and a changed field
        # definition needs a linked registration (design item 24, A.5, A.10).
        if len(v["lineage"]["predecessors"]) != 1:
            raise PreregError("lineage.predecessors: a schema-8 registration must name "
                              "exactly 1 predecessor SHA-256")
        _check_acceptance(v, history_start, history_end)
        acceptance = v["data"]["acceptance"]
    return Prereg(
        id=v["id"], raw=v, sha256=digest, symbols=v["universe"]["symbols"],
        benchmark=v["universe"]["benchmark"], risk_free_proxy=v["universe"]["risk_free_proxy"],
        history_start=history_start, history_end=history_end,
        calendar_name=v["calendar"]["name"], calendar_version=v["calendar"]["version"],
        calendar_sha256=v["calendar"]["sha256"], sizing=sizing, costs=costs, fees=fees,
        initial_equity_usd=v["account"]["initial_equity_usd"], limits=v["limits"],
        grid_order=order, trials=grid["trials"], cumulative_trials=v["lineage"]["cumulative_trials"],
        quality=quality, walk_forward=v["walk_forward"], data_source=v["data"]["source"],
        data_plan=v["data"]["plan"], field_definitions=v["data"]["field_definitions"],
        schema=schema_id, predecessors=v["lineage"]["predecessors"],
        prior_trials=v["lineage"]["prior_trials"], acceptance=acceptance)


def check_lineage(prereg: Prereg, prereg_dir: str | Path) -> None:
    """Check the trial accounting of a registration against its folder (A.5, T75).

    The loader checks only the sum cumulative_trials = prior_trials + trials.
    A first registration names no predecessor and inherits 0 trials. A linked
    registration names exactly 1 predecessor. Exactly 1 file in the folder must
    have that SHA-256: a registration with another id, stored under its own id as
    ``<id>.toml``. prior_trials must equal the cumulative_trials of that file, so a
    copied predecessor [lineage] table, a wrong count or a duplicate file is refused
    (review of PR #10 at 942e982). A renamed copy of the predecessor bytes, such as
    ``old-draft.toml``, is not the named predecessor: it is refused, also when the file
    ``<id>.toml`` of the predecessor was changed (follow-up of the reviews at 942e982
    and 9c833d2)."""
    directory = Path(prereg_dir)
    if not prereg.predecessors:
        if prereg.schema == REGISTRATION_SCHEMA_8:
            raise PreregError("lineage.predecessors: a schema-8 registration must name "
                              "exactly 1 predecessor SHA-256")
        if prereg.prior_trials != 0:
            raise PreregError(f"lineage.prior_trials {prereg.prior_trials} must be 0 for a "
                              "first registration with no predecessor")
        return
    if len(prereg.predecessors) != 1:
        raise PreregError(f"lineage.predecessors names {len(prereg.predecessors)} SHA-256 "
                          "values; a linked registration names exactly 1")
    digest = prereg.predecessors[0]
    if digest == prereg.sha256:
        raise PreregError("lineage.predecessors names the SHA-256 of the registration itself")
    matches = [path for path in sorted(directory.glob("*.toml"))
               if sha256_hex(path.read_bytes()) == digest]
    if not matches:
        raise PreregError(f"no registration file in {directory} has the predecessor SHA-256 {digest}")
    if len(matches) > 1:
        names = ", ".join(path.name for path in matches)
        raise PreregError(f"{len(matches)} files in {directory} have the predecessor SHA-256 "
                          f"{digest} ({names}); exactly 1 is required")
    predecessor = load_registration(matches[0])
    if predecessor.id == prereg.id:
        raise PreregError(f"the predecessor file {matches[0].name} has the same id {prereg.id!r}")
    if matches[0].name != f"{predecessor.id}.toml":
        raise PreregError(f"the file {matches[0].name} with the predecessor SHA-256 is not the "
                          f"named predecessor file {predecessor.id}.toml (a renamed copy)")
    if prereg.prior_trials != predecessor.cumulative_trials:
        raise PreregError(f"lineage.prior_trials {prereg.prior_trials} differs from the "
                          f"cumulative_trials {predecessor.cumulative_trials} of the predecessor "
                          f"{matches[0].name}")


@dataclass(frozen=True)
class Approval:
    registration: str
    proposal_commit: str
    registration_sha256: str
    evidence_sha256: str
    resolutions_initial_sha256: str
    approved_by: str
    approved_on: str
    gate: str
    sha256: str


def load_approval(path: str | Path) -> Approval:
    data, digest = _read_toml(Path(path))
    if data.get("schema") != APPROVAL_SCHEMA:
        raise PreregError(f"approval schema must be {APPROVAL_SCHEMA!r}")
    v = _validate(data, _APPROVAL_SCHEMA, "")
    return Approval(v["registration"], v["proposal_commit"], v["registration_sha256"],
                    v["evidence_sha256"], v["resolutions_initial_sha256"], v["approved_by"],
                    v["approved_on"], v["gate"], digest)


@dataclass(frozen=True)
class ResolutionsFile:
    registration: str
    entries: tuple[Resolution, ...]
    sha256: str
    initial_bytes: bytes


def load_resolutions(path: str | Path, *, registration_schema: str = REGISTRATION_SCHEMA) -> ResolutionsFile:
    raw = Path(path).read_bytes()
    data, digest = _read_toml(Path(path))
    if data.get("schema") != RESOLUTIONS_SCHEMA:
        raise PreregError(f"resolutions schema must be {RESOLUTIONS_SCHEMA!r}")
    registration = data.get("registration")
    if not isinstance(registration, str) or not registration:
        raise PreregError("resolutions.registration must be a non-empty string")
    entries_raw = data.get("entry", [])
    if not isinstance(entries_raw, list):
        raise PreregError("resolutions entry must be a list of tables")
    entries: list[Resolution] = []
    for item in entries_raw:
        # The removed inline replacement table is an unknown field (ruling L-8). Only
        # the fields retained by items 7 and 13 are accepted. The structured source_url
        # is optional in the file but required for a confirmation (X1); the free-text
        # independent_source carries the date, digest and explanation.
        item = dict(item)
        source_url = item.pop("source_url", "")
        if not isinstance(source_url, str):
            raise PreregError("entry.source_url must be a string")
        # A supply_missing_fact split notice (item 17) or a correct_fact close correction
        # (item 20) supplies only these fields. They are optional in the file and empty
        # for every other kind.
        if registration_schema == REGISTRATION_SCHEMA_8:
            # Item 27: the public file holds no quotation and no price. Each check-12
            # entry, each correction and each split-notice supply binds a private quotation
            # file by quotation_sha256 (draft 1.4, rules 7 and 10). A key that would hold a
            # quotation or a price is refused, also when it is empty.
            public = sorted(_PRICE_KEYS & set(item))
            if public:
                raise PreregError(f"entry.{public[0]}: a schema-8 resolutions file holds no "
                                  "quotation and no price; bind a private quotation file by "
                                  "quotation_sha256")
            optional = _OPTIONAL_KEYS_8
        else:
            optional = _OPTIONAL_KEYS_7
        notice_fields = {}
        for name in optional:
            value = item.pop(name, "")
            if not isinstance(value, str):
                raise PreregError(f"entry.{name} must be a string")
            notice_fields[name] = value
        v = _validate(item, _ENTRY_SCHEMA, "entry")
        entries.append(Resolution(v["kind"], v["record_digest"], v["independent_source"],
                                  v["reviewer"], v["replacement_digest"], v["author"], source_url,
                                  **notice_fields))
    extra = set(data) - {"schema", "registration", "entry"}
    if extra:
        raise PreregError(f"unknown key: {', '.join(sorted(extra))}")
    # The initial content is everything before the first [[entry]] table header at the
    # start of a line (a comment that mentions [[entry]] is not a header). The line break
    # that introduces the first entry is not part of the frozen initial content, so the
    # owner can append entries without changing the approved initial hash (R18).
    text = raw.decode("utf-8")
    match = re.search(r"^\[\[entry\]\]", text, re.MULTILINE)
    if match:
        initial_text = text[:match.start()]
        if initial_text.endswith("\n"):
            initial_text = initial_text[:-1]
        initial = initial_text.encode("utf-8")
    else:
        initial = raw
    return ResolutionsFile(registration, tuple(entries), digest, initial)


def evidence_sha256(path: str | Path) -> str:
    return sha256_hex(Path(path).read_bytes())


def check_calendar(prereg: Prereg, calendar: ExchangeCalendar) -> None:
    """The calendar name, version and hash must equal the registration (T24)."""
    if calendar.name != prereg.calendar_name or calendar.version != prereg.calendar_version:
        raise PreregError("the calendar name/version differs from the registration")
    if calendar.sha256 != prereg.calendar_sha256:
        raise PreregError("the calendar hash differs from the registration")


def check_fold_dates(prereg: Prereg, calendar: ExchangeCalendar) -> None:
    """Compute the fold dates from the calendar and refuse a difference (T24)."""
    wf = prereg.walk_forward
    folds = compute_folds(calendar, train_sessions=wf["train_sessions"], gap_sessions=wf["gap_sessions"],
                          test_sessions=wf["test_sessions"], step_sessions=wf["step_sessions"],
                          first_train_open=_iso_date(wf["first_train_open"], "walk_forward.first_train_open"),
                          count=len(wf["train_starts"]))
    train_starts = [f.train_start.isoformat() for f in folds]
    test_starts = [f.test_start.isoformat() for f in folds]
    if train_starts != list(wf["train_starts"]):
        raise PreregError("the computed training starts differ from the registration")
    if test_starts != list(wf["test_starts"]):
        raise PreregError("the computed test starts differ from the registration")
    if folds[-1].test_end.isoformat() != wf["last_test_end"]:
        raise PreregError("the computed last test end differs from the registration")


def check_limits_and_sizing(prereg: Prereg, limits: Any, sizing_config: Any,
                            allowed_symbols: tuple[str, ...]) -> None:
    """The registered [limits] and [sizing] must equal the loaded config (C.3, A.12)."""
    reg = prereg.limits
    for key in ("max_order_notional", "max_orders_per_session", "max_turnover_per_session",
                "max_weight_per_symbol", "max_gross_exposure", "min_cash_buffer",
                "daily_loss_limit", "max_drawdown_from_peak", "max_price_deviation", "buy_reserve"):
        if Decimal(str(getattr(limits, key))) != Decimal(str(reg[key])):
            raise PreregError(f"limits.{key} differs from the registration")
    if tuple(limits.allowed_order_types) != tuple(reg["allowed_order_types"]):
        raise PreregError("limits.allowed_order_types differs from the registration")
    if tuple(allowed_symbols) != tuple(prereg.symbols):
        raise PreregError("allowed_symbols must equal the universe")
    for key in ("headroom", "rebalance_band", "share_mode", "quantity_step", "min_order_notional_usd"):
        reg_value = getattr(prereg.sizing, key)
        cfg_value = getattr(sizing_config, key)
        if isinstance(reg_value, Decimal):
            if Decimal(str(cfg_value)) != reg_value:
                raise PreregError(f"sizing.{key} differs from the registration")
        elif cfg_value != reg_value:
            raise PreregError(f"sizing.{key} differs from the registration")


BUILD_SCHEMA = "trada/prereg-build/1"
VINTAGES_SCHEMA = "trada/prereg-vintages/1"

_BUILD_SCHEMA: dict[str, Any] = {
    "schema": "str", "registration": "str", "code_commit": "str",
    "source_tree_digest": "str", "settings_digest": "str",
    "review_references": "str_list", "authorized_by": "str", "authorized_on": "str",
}

_VINTAGE_ENTRY_SCHEMA: dict[str, Any] = {
    "number": "int", "snapshot_digest": "str", "source": "str", "plan": "str",
    "schema": "str", "retrieval_time": "str", "calendar_hash": "str", "scope": "str",
    "ledger_identity": "str", "acceptance_report_digest": "str",
    "accepted_by": "str", "accepted_on": "str", "reason": "str", "predecessor": "int",
}


@dataclass(frozen=True)
class Build:
    registration: str
    code_commit: str
    source_tree_digest: str
    settings_digest: str
    review_references: tuple[str, ...]
    authorized_by: str
    authorized_on: str
    sha256: str


def load_build(path: str | Path) -> Build:
    data, digest = _read_toml(Path(path))
    if data.get("schema") != BUILD_SCHEMA:
        raise PreregError(f"build schema must be {BUILD_SCHEMA!r}")
    # A.10: the build file supports later reviewed authorizations as append-only
    # [[entry]] tables; the newest entry authorizes the running package (review 4).
    if "entry" in data:
        entries_raw = data["entry"]
        if not isinstance(entries_raw, list) or not entries_raw:
            raise PreregError("build entry must be a non-empty list of tables")
        extra = set(data) - {"schema", "registration", "entry"}
        if extra:
            raise PreregError(f"unknown key: {', '.join(sorted(extra))}")
        entry_schema = {k: v for k, v in _BUILD_SCHEMA.items() if k not in {"schema", "registration"}}
        newest = None
        for item in entries_raw:
            v = _validate(item, entry_schema, "entry")
            newest = Build(data["registration"], v["code_commit"], v["source_tree_digest"],
                           v["settings_digest"], v["review_references"], v["authorized_by"],
                           v["authorized_on"], digest)
        return newest
    v = _validate(data, _BUILD_SCHEMA, "")
    return Build(v["registration"], v["code_commit"], v["source_tree_digest"],
                 v["settings_digest"], v["review_references"], v["authorized_by"],
                 v["authorized_on"], digest)


@dataclass(frozen=True)
class Vintage:
    number: int
    snapshot_digest: str
    source: str
    plan: str
    schema: str
    retrieval_time: str
    calendar_hash: str
    scope: str
    ledger_identity: str
    acceptance_report_digest: str
    accepted_by: str
    accepted_on: str
    reason: str
    predecessor: int = 0


@dataclass(frozen=True)
class VintagesFile:
    registration: str
    entries: tuple[Vintage, ...]
    sha256: str

    @property
    def newest(self) -> Vintage | None:
        return self.entries[-1] if self.entries else None


def load_vintages(path: str | Path) -> VintagesFile:
    data, digest = _read_toml(Path(path))
    if data.get("schema") != VINTAGES_SCHEMA:
        raise PreregError(f"vintages schema must be {VINTAGES_SCHEMA!r}")
    registration = data.get("registration")
    if not isinstance(registration, str) or not registration:
        raise PreregError("vintages.registration must be a non-empty string")
    entries_raw = data.get("entry", [])
    if not isinstance(entries_raw, list):
        raise PreregError("vintages entry must be a list of tables")
    entries: list[Vintage] = []
    for item in entries_raw:
        v = _validate(item, _VINTAGE_ENTRY_SCHEMA, "entry")
        if v["scope"] not in ("train-1", "full"):
            raise PreregError("vintage scope must be 'train-1' or 'full'")
        # A finalized owner entry, not the printed template (ruling L-5). The acceptance
        # date must be a real ISO date; the owner and reason are trimmed before the
        # check, so whitespace or a padded template cannot stand in (review 11).
        try:
            date.fromisoformat(v["accepted_on"])
        except ValueError:
            raise PreregError("vintage accepted_on must be a real ISO date (YYYY-MM-DD)")
        owner = v["accepted_by"].strip()
        reason = v["reason"].strip()
        if not owner or re.fullmatch(r"<[^>]*>", owner):
            raise PreregError("vintage accepted_by must name the owner, not the printed template")
        if not reason or re.fullmatch(r"<[^>]*>", reason):
            raise PreregError("vintage reason must be completed, not the printed template")
        entries.append(Vintage(v["number"], v["snapshot_digest"], v["source"], v["plan"],
                               v["schema"], v["retrieval_time"], v["calendar_hash"], v["scope"],
                               v["ledger_identity"], v["acceptance_report_digest"],
                               owner, v["accepted_on"], reason, v["predecessor"]))
    extra = set(data) - {"schema", "registration", "entry"}
    if extra:
        raise PreregError(f"unknown key: {', '.join(sorted(extra))}")
    # The registered source_switch rule: all entries name the source of entry 1. A
    # registration that names no vendor relies on this check (draft section 4, item 5).
    if entries and any(e.source != entries[0].source for e in entries):
        raise PreregError("all vintage entries must name the source of entry 1 "
                          "(a source switch needs a new linked registration)")
    # Unique, sequential numbers; each entry names its predecessor (A.10, R19).
    for i, entry in enumerate(entries, start=1):
        if entry.number != i:
            raise PreregError("vintage numbers must be unique and sequential from 1")
        if entry.predecessor != i - 1:
            raise PreregError(f"vintage {entry.number} must name predecessor {i - 1}")
    return VintagesFile(registration, tuple(entries), digest)
