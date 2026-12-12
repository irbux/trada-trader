# base-trend-002 evidence

Registration: `base-trend-002.toml`. Schema `trada/prereg/8`. Strategy `trend_rank`, version 1.
This file holds the evidence for the linked registration base-trend-002 of trada-0004.
It is public. It holds no price data except the one control value 23.34 USD, and no CUSIP number.
The implementer wrote it on 2026-12-12 and verified each SHA-256 below on that date.
The SME checks this evidence after commit 1.

## 1. The evidence of base-trend-001 applies unchanged

The universe, the roster, the fee document and the calendar do not change.
The file `base-trend-001.evidence.md` (SHA-256
`172d2d9200f94c76fd46b193991664f1c99f9d11d73d08d2629772210c60857e`) holds their evidence.
Every section of that file applies to base-trend-002 unchanged: the 9 fixed mandates,
the fund rule, the breadth criterion, the SEC 13(f) roster lists, the issuer documents
of the contenders, the ADRE rationale, the fee schedule, the XNYS calendar and the
Alpaca paper asset details. The 9 funds, the risk-free proxy SHV, the benchmark SPY,
the 300 USD paper account and the fractional share mode do not change.
The strategy, the grid, the folds, the limits, the costs, the sizing and the gates
do not change. 21 of the 24 tables of the registration are equal to base-trend-001.

## 2. Lineage

| Item | Value |
|---|---|
| Predecessor file | `base-trend-001.toml` |
| Predecessor SHA-256 | `eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1` |
| Predecessor proposal commit | `b2c967335509eee835a58d826adf9124d9a61277` |
| Predecessor approval commit | `3b9c8cfd51add665412aacff7711e28bcfe9a2bf` |
| Reviewed code commit | `ec3f9ba5f8ed259efdfda72b64d84ccc253cceea` |

The first proposal commit of base-trend-001 was `e667d93`. The SME corrected the
evidence file in commit `b2c9673`; the approval file names that commit. The reviewed
code commit is the merge of trada-trader PR #7. The registration names the predecessor
by its SHA-256 in `[lineage] predecessors`.

The trial count follows design A.5: `prior_trials = 6` inherits the cumulative
registered count of base-trend-001, and `cumulative_trials = 12` adds the same 6
variants. No variant was dropped. A repeated run of an identical variant makes no
new trial.

## 3. Attempts under base-trend-001

base-trend-001 has 0 real-data runs and 0 accepted vintages. No result selected any
value of base-trend-002.

The old research ledger records the attempts. It holds 2 records. Its head hash is
`sha256:0db0ea519dfe22455d0ce9b7f7da2dc30c4db0af4100c626cccf28961746e611`.
The owner printed this value with `trada research verify` on 2026-12-12.

The owner read the head hash with this command, with `TRADA_RESEARCH_DIR` set to the
old research folder:

```
trada research verify
```

The command prints `ok: <N> records, head <hash>`. The head hash is the `hash` field
of the last record of `<research>/ledger/run-ledger.jsonl`.

The `fetch` record of EODHD generation g1 stays in that old ledger. base-trend-002
uses a new research folder, because the ledger genesis names one registration. The
guard refuses a ledger whose genesis names another registration. The new folder can
accept generation g1 with no new download.

## 4. Why a successor is needed

Design item 24 (owner decision 2026-12-12) replaces the field rules. The close-gate
study showed that Tiingo and EODHD agree almost equally with the GLD sponsor and
Bloomberg values at every tolerance. The gap is the difference between the official
listing-exchange close and the consolidated close, not vendor error. A proof of the
exact trade convention needs licensed exchange tape data. The pipeline spec asks
only for historical daily bars.

Items 21 and 23 are history: item 24 replaces their gates. Items 25 and 26 give the
acceptance rules: the EEM control and one gross-error check of the open and the close
against Kibot. A changed field definition needs a new linked registration with trial
accounting (design A.5 and A.10). The strategy, the universe, the folds, the limits,
the costs, the sizing, the stop rule and the gates stay the same.

## 5. The field definitions and their limit

- Close: the raw consolidated regular-session daily close, as the source gives it.
- Open: the raw regular-session open, as the source gives it.
- Volume: consolidated daily volume. Extended-hours volume is permitted. The code
  uses volume only for the bar class.

Limit statement: the registration claims no trade convention for the open and the
close, and it states this limit. A proof of the exact trade convention needs licensed
exchange tape data. An unknown trade convention rejects no source. An unknown field
or share basis rejects a source.

Session evidence (item 26): the agreement of each open and each close of every vendor
bar with Kibot within the 1% limit shows the regular session. A flagged field needs a
resolution first. A source document must show only the field and the share basis; it
need not name the session. This evidence is for the vintage only. It qualifies no
paper feed and proves no trade equivalence.

## 6. The EEM control and its 2 copies

The close of EEM on 2008-10-28 in the accepted rows must equal 23.34 USD. The owner
decision of 2026-12-11 (design item 20) sets this control value. Two independent
public copies give that close. The SME retrieved both on 2026-12-11. They are kept
outside git, in the private task evidence folder `trada-0004-evidence/`. The
implementer verified both SHA-256 values on 2026-12-12.

| Source | Address | Local file | SHA-256 |
|---|---|---|---|
| Yahoo Finance | https://query1.finance.yahoo.com/v8/finance/chart/EEM?period1=1225065600&period2=1225238400&interval=1d | `eem-closes-2008-10-28-yahoo-finance-2026-12-11.txt` | `72f4d9b195f13fec7775319f75e2d9cd3f1e50f99bd5150406647c7b88183051` |
| Financial Times | https://markets.ft.com/data/equities/ajax/get-historical-prices?startDate=2008%2F10%2F27&endDate=2008%2F10%2F28&symbol=96178 | `eem-closes-2008-10-28-ft-markets-2026-12-11.html` | `273a5c448807ad33adfaf8eaf804c12f5e59951cec5ef660708780f742f6801c` |

Both copies state the close 23.34 USD for EEM on 2008-10-28. The registration holds
no address and no digest for this control; this file names the 2 copies. The control
passes as delivered, or after a verified `correct_fact` correction under the item 20
evidence rules.

## 7. The Kibot documents

The gross-error check compares the open and the close of every vendor bar with Kibot
unadjusted daily data. The licence permits private archives and internal use. The
files and each row-level result stay private. The saved copies are in
`trada-0004-evidence/concordance/references/`, retrieved on 2026-12-11. The
implementer verified each SHA-256 on 2026-12-12.

| Document | Address | Local file | SHA-256 |
|---|---|---|---|
| Licence | https://www.kibot.com/license.html | `licence.txt` | `c075290c15ec2c8de3d53f89933fa4a7dd2b6fe5dc1e1718e39b0d5cda0fbb82` |
| Method | https://www.kibot.com/quality/data-comparison.html | `method.txt` | `3275ab3d4c428aca8a5560f5601dd938929a04e87b7d2b679e6e1d48ece7c335` |
| Comparison permission | https://www.kibot.com/quality/update-timing-and-quality-checks.html | `comparison-permission.txt` | `7cb0564ff5e2a8b713cfb2a26d876c3cfaf872cb4f50fd73663ba159b3ff61d7` |

The method document states that the Kibot daily open and close are regular-session
values: the open is the first regular-session print and the close is the last
regular-session print. This is the session evidence of the second source (item 26(a)).
The 10 train-1 Kibot files cover 2005-01-03 to 2011-02-01 (SHV from 2007-01-11), each
with a receipt. The later `full` vintage needs a new paid delivery of the full
registered range; that is an owner action after the seal lifts.

## 8. The origin of the 1% limit

The SME sized 20 bps from the round-trip cost of the strategy. At 20 bps, EODHD
generation g1 differs from Kibot on 1,168 train-1 fields, mostly from the different
close convention. The owner saw the flag counts at 4 limits and chose the limit as a
judgement of what is a gross error for this strategy (design item 25, owner decision
2026-12-12):

| Limit | Flagged train-1 fields |
|---|---|
| 20 bps | 1,168 |
| 50 bps | 228 |
| 100 bps | 44 |
| 200 bps | 13 |

The owner chose 1% (100 bps), inclusive, relative to Kibot, shared by the open and
the close. The rule flags a field when `10,000 x abs(source - Kibot) > 100 x Kibot`.
Equality is not a flag. Each flagged field needs a resolution:
`confirm_reported_value` from an independent public source, or `correct_fact` under
the item 20 evidence rules. An unresolved flag blocks acceptance.

## 9. Limits of this evidence

- The saved copies are current pages. They can change after retrieval. The SHA-256
  values bind the exact bytes read on 2026-12-11.
- The implementer did not read the old research folder. The head hash and the record
  count are the values that the owner printed on 2026-12-12.
- No backtest ran under base-trend-002. No strategy or fund performance result was
  read for this registration.
- The 44 flagged train-1 fields still need an independent reviewer and the binding
  to the finding digests before the vintage acceptance. That work follows the code
  pull request; it is not part of this proposal.
