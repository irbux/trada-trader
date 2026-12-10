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
days. Readers open the cache read-only; only the fetcher writes.

## Fetch commands

`trada fetch` ships three commands. They run in this order:

1. `trada fetch bars` writes one generation. It fetches the nine traded funds
   from the registered start and the risk-free proxy SHV from its first session
   (2007-01-05). It compares the new generation with the prior one and records
   the visible revisions; later revisions stay sealed.
2. `trada fetch check` runs the quality checks on the bounded train-1 rows (up to
   2011-02-01). It applies the valid committed resolutions first, verifies the
   dated vendor field evidence, and writes an acceptance report and a ledger
   `acceptance_report` receipt. A failed recheck records a non-passing receipt
   that invalidates an earlier pass.
3. `trada fetch snapshot` is the owner's acceptance act. It refuses unless the
   newest recorded check for the current generation is a pass whose digest equals
   the report file. It writes the read-only `snapshots/vintage-N` with exactly the
   resolved bounded rows, stages them privately and publishes with one atomic
   rename, records `vintage_accepted`, and prints the `vintages.toml` entry.

Prerequisites for every fetch command: the committed approval (commit 2), the
committed reviewed build (commit 3) whose source-tree and settings digests match
the running package, and a ledger whose genesis matches the registration. The
working authorization files must equal their committed bytes at HEAD. A vintage
is not a prerequisite for `bars` or `check`. `check` also needs
`TRADA_FIELD_EVIDENCE`, the dated vendor field documentation with saved copies.

After `fetch snapshot` prints the entry, the owner commits it as
`prereg/base-trend-001.vintages.toml` (commit 4). Only then can the guarded
real-data run use the accepted vintage.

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
kind, ex_date, pay_date, record_date, amount, split_new, split_old, announced_on, announcement_evidence_kind, announcement_time, cash_in_lieu, cash_in_lieu_pay_date, cash_in_lieu_amount, cash_in_lieu_announced_on, cash_in_lieu_evidence_kind, cash_in_lieu_announcement_time
```

- `kind`: `dividend`, `split` or `termination`.
- `ex_date`: ISO date. For a termination this is the last trading date.
- `pay_date`, `record_date`: ISO dates or empty. A dividend needs a pay date.
- `amount`: decimal string. For a dividend it is the cash paid for each share as
  paid on the ex-date basis. It is never restated by a later split: a split after
  the ex-date changes neither this amount nor the booked cash nor the total-return
  step of the ex-date. Only a split on the SAME ex-date converts a per-new-share
  amount once, so the distribution for each old share is `amount * F` (A.8); the
  entitlement uses the share count before both actions. With no same-day split
  `F` is 1 and the distribution equals the amount. For a termination it is the
  liquidation rate: USD for each share on the termination-day share basis. The
  book value is the held quantity times this rate, rounded half up to the cent.
  An empty value is unresolved consideration and stops the run; a numeric `0` is a
  known zero rate. Reading the unrestated vendor field is the fetch adapter's job.
- `split_new`, `split_old`: decimal strings, both required for a split.
  `F = split_new / split_old`.
- `announced_on`: ISO date or empty. The vendor's declaration date.
- `announcement_evidence_kind`: `date_only`, `date_time` or empty. A date-only
  notice on the decision session is not known before the next open.
- `announcement_time`: `HH:MM:SS` or empty, only with `date_time` evidence. A
  timed notice at or after the exchange close is not known before the next open.
- `cash_in_lieu`: `true` or empty. A split flag for a fractional-share settlement.
- `cash_in_lieu_pay_date`: the documented settlement pay date. A documented
  settlement needs the flag, a pay date AND an explicit rate; without a rate the
  below-step part stays an exact-decimal asset (Q4).
- `cash_in_lieu_amount`: the settlement rate, in USD for each NEW share on the
  ex-date basis of the split that made the residual. It is not a total for a
  holding. The claim is the frozen residual times this rate, rounded half up to
  the cent. A later split never changes the claim; it only converts the residual
  shares. At the posting the book pays only the held part of the residual: an
  intervening sale already paid the sold part at the market price (B1, Q-B).
- `cash_in_lieu_announced_on`, `cash_in_lieu_evidence_kind`,
  `cash_in_lieu_announcement_time`: the settlement's own notice, with the same
  evidence rules as the split notice. The claim posts at the first close at which
  this notice was available, never before it.

A generation written with the original nine-column header still reads: the added
fields default to empty.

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