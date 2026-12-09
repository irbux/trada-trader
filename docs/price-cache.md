# Trada price cache format, version 1

This document defines the shared price cache. It holds no data. The owner of the
format and of the fetch job is trada-trader. A second reader (for example
TradingAgents) follows this document and imports no trada-trader code. A format
change needs a new version folder (`v2/`) and a task that names both repositories.

## Layout

```text
<cache>/v1/<source>/generations/<generation-id>/bars/<SYMBOL>.csv
<cache>/v1/<source>/generations/<generation-id>/events/<SYMBOL>.csv
<cache>/v1/<source>/generations/<generation-id>/manifest.json
<cache>/v1/<source>/CURRENT
```

`<cache>` is `TRADA_CACHE_DIR`. It is required and has no default in code.
`<source>` is the one licensed source name (for example `eodhd`). A folder named
`synthetic` in a cache is still real data: only the package's seeded builder
makes synthetic data.

## One generation is one unit

The fetcher writes all bars, all events and the manifest into a new generation
folder. Then it replaces `CURRENT` with one atomic rename. A reader reads
`CURRENT` one time and then reads only that folder. So a reader can never combine
a new bar file with an old split file. The fetcher keeps old generations for 7
days. Readers open the cache read-only; only `trada fetch` writes.

## Bar rows

CSV with a header. Columns, in order:

```text
date, bar_class, open, high, low, close, volume, vendor_adj_close
```

- `date`: ISO date `YYYY-MM-DD`. A bar has a date and no time of day.
- `bar_class`: one of `regular`, `no_trade`, `no_eligible_price`.
  - `regular`: the bar has an open and a close under the registered field
    definitions. It needs `open`, `high`, `low` and `close`, each above 0.
  - `no_trade`: the source shows no regular-session trade for the session. No
    price field is required.
  - `no_eligible_price`: the source shows volume and no eligible open or close.
- `open`, `high`, `low`, `close`: as-traded prices, decimal strings. Empty when
  the bar class does not carry them. A missing field with no explanation is a
  data error. A bar with an eligible open and no close is a data error; it is
  never turned into a `no_trade` bar.
- `volume`: regular-session consolidated volume, a decimal string. The code uses
  it only to set the bar class. A positive volume alone establishes no open and
  no close.
- `vendor_adj_close`: the vendor's own adjusted close, a decimal string. It is
  used only for the adjustment checks (6 and 7). The strategy never sees it.

## Event rows

CSV with a header. Columns, in order:

```text
kind, ex_date, pay_date, record_date, amount, split_new, split_old, announced_on, announcement_evidence_kind
```

- `kind`: `dividend`, `split` or `termination`.
- `ex_date`: ISO date. For a termination this is the last trading date.
- `pay_date`, `record_date`: ISO dates or empty. A dividend needs a pay date.
- `amount`: decimal string. For a dividend it is the cash paid for each share as
  paid on the ex-date. When a split falls on the same date, the distribution for
  each old share is `amount * F`. For a termination it is the proceeds.
- `split_new`, `split_old`: decimal strings, both required for a split.
  `F = split_new / split_old`.
- `announced_on`: ISO date or empty. The vendor's declaration date.
- `announcement_evidence_kind`: `date_only`, `date_time` or empty. A date-only
  notice on the decision session is not known before the next open.

## Manifest

`manifest.json` holds:

- `schema` = `trada/price-cache/1`, `source`, `plan`, `terms_version`,
  `retrieval_time`, `cutoff_session`, `calendar_name`, `calendar_version`,
  `calendar_sha256`, `generation_id`.
- `files`: one entry for each bar and event file with `symbol`, `kind`,
  `first_date`, `last_date`, `row_count`, `sha256` (of the file bytes) and
  `content_digest`.
- `generation_digest`: the canonical-JSON SHA-256 over all of the above.

## Content digest

The content digest covers the date, the bar class and the as-traded OHLC for a
bar file, and every event field (with the announcement date and its kind of
evidence) for an event file. It leaves out the size of the volume and
`vendor_adj_close`, because the vendor restates both after a later split or
dividend. The comparison of session inputs with a snapshot uses the content
digest. A restated volume above 0 or a restated `vendor_adj_close` does not change
it; a changed bar class, close or event does.

## Reader rules

- A reader pins one generation and reads no row after its as-of cutoff.
- An unknown schema version is refused.
- A later reader may fall back to its own vendor call when the cache is missing,
  stale or unknown, and must log the source of each fallback value. A fallback
  value can never supply a certified base signal and can never enter a research
  snapshot.