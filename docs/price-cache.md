# Trada price cache format, version 1

This document defines the shared price cache. It holds no data. The owner of the
format and of the fetch job is trada-trader. A second reader (for example
TradingAgents) follows this document and imports no trada-trader code. A format
change needs a new version folder (`v2/`) and a task that names both repositories.

## Layout

```text
<cache>/v1/<source>/generations/<generation-id>/bars/<SYMBOL>.csv
<cache>/v1/<source>/generations/<generation-id>/events/<SYMBOL>.csv
<cache>/v1/<source>/generations/<generation-id>/later/<SYMBOL>.json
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

The `bars/` and `events/` files hold only the training rows (sessions up to and
including 2011-02-01). The `later/<SYMBOL>.json` files hold the vendor rows for later
sessions exactly as delivered, raw and unread. No code parses, checks, stores in a
report or prints anything about a later session. The manifest lists each later file
with its SHA-256 only. Changing a later row, even a malformed one, changes neither the
training acceptance decision nor any training result.

## Fetch commands

`trada fetch` ships three commands. They run in this order:

1. `trada fetch bars` writes one generation. It requests the nine traded funds from the
   registered start (2005-01-03) and the risk-free proxy SHV from its fund inception
   (2007-01-05), through the registered end. The required SHV coverage starts at its first
   trading session (2007-01-11), not the inception: the vendor has no bar before the first
   session. The cash-rate model uses rate 0 before the inception. It validates the training
   rows and keeps the later rows raw and unread. It records a ledger `fetch` record naming
   the generation. The real fetch needs `EODHD_API_TOKEN`; with no credential it refuses
   before any request.
2. `trada fetch check` runs the quality checks on the bounded train-1 rows (up to
   2011-02-01) as a preview. It verifies the dated vendor field evidence and the
   committed confirmations, and accepts nothing: it writes no report and no receipt.
3. `trada fetch snapshot` is the owner's acceptance act. It runs the same checks on
   exactly those rows in the same process, so acceptance never depends on an earlier
   report file. Only when every check passes does it write the read-only
   `snapshots/vintage-N`, the acceptance report beside it, and a ledger
   `vintage_accepted` record, and print the `vintages.toml` entry. It checks its running
   build and settings against the build authorization. A failed check writes nothing.
   Before and under the exclusive allocation lock on `TRADA_RESEARCH_DIR`,
   `trada fetch snapshot` walks the whole research folder without following links,
   checks that `ledger/run-ledger.jsonl` and `ledger/.lock` have link count 1, checks
   that a non-empty `ledger/run-ledger.jsonl` ends with a newline, and
   checks all `vintage_accepted` receipt numbers. It refuses with exit 64 if any
   symbolic link exists in the research folder, if the ledger file or lock has hard
   links, if a non-empty ledger file has no final newline, if the scan cannot complete,
   or if receipt numbers are malformed, duplicate, missing or gapped. For
   `prereg/<id>.vintages.toml`, a missing file, a zero-byte file and a valid file with
   no entries each mean no committed vintage. An invalid or unreadable `vintages.toml`
   file, or an entry with no ledger receipt, refuses with exit 64. A refusal before
   publication creates no files and no folders. `trada fetch snapshot` creates its
   temporary staging root exclusively, publishes with an atomic no-replace rename, and
   never removes or replaces an existing vintage folder. When
   `snapshots/vintage-<next>` exists, the command refuses with exit 64 and changes no
   data. Follow "Manual snapshot recovery runbook" below. On a staging error or target
   collision, the command removes only a staging folder created by the current
   operation.

Prerequisites for every fetch command: the approval (commit 2), the reviewed build
(commit 3), and a ledger whose genesis matches the registration. The registration,
evidence and initial resolutions hashes must equal the approval file, and the running
source tree and effective settings must equal the newest build entry. A vintage is not
a prerequisite for `bars` or `check`. `check` and `snapshot` also need
`TRADA_FIELD_EVIDENCE`, the dated vendor field documentation with saved copies.

Three resolution kinds are applied. `confirm_reported_value` clears one check-3 flag (a
large move, a large dividend or repeated equal closes); it changes no data.
`supply_missing_fact` fills the empty notice date of one split row (below).
`correct_fact` corrects the close of one flagged regular bar (below). Any other
resolution kind (`document_halt`, `document_termination`) stops the check.

The examples in this section use the schema-7 form of base-trend-001: the public
entry holds `quoted`, `quoted_2` and `corrected_close`. A schema-8 registration
(base-trend-002) refuses these keys. Its entries name a private quotation file in
`quotation_sha256`; see "Base-trend-002 (schema 8): private quotation files" below.

A confirmation must carry a structured `source_url` field: exactly one issuer HTTPS
URL and no other text. The host check reads only this field; it never reads the free
text for hosts. It refuses the data vendor host (and every subdomain) and the
fee-document host. Put the retrieval date and the saved-copy SHA-256 in the free-text
`independent_source` field; the saved copy must exist under the research `acceptance/`
folder with that digest. Example with placeholder values:

```toml
[[entry]]
kind = "confirm_reported_value"
record_digest = "sha256:<64 hex digits of the flagged record>"
source_url = "https://issuer.example/notice"
independent_source = "issuer notice, retrieved 2026-12-08, saved copy sha256:<64 hex digits>"
reviewer = "<reviewer name>"
replacement_digest = "sha256:<64 hex digits of the unchanged record>"
author = "<author name>"
```

A `supply_missing_fact` resolution fills the empty notice date of one split row that
check 11 flags as not known before the open of its ex-date. It supplies `announced_on`
and `announcement_evidence_kind` (`date_only`, or `date_time` with an `announcement_time`)
and nothing else: the ex-date, ratio and settlement fields stay as delivered. The notice
date must be before the ex-date. It needs the same registered fields and the same
structured `source_url`, saved copy and reviewer rules as a confirmation, plus a `quoted`
passage that occurs in the saved copy. One fact per quotation: the quotation must state
exactly one date, and it must equal `announced_on`. A `date_time` notice needs exactly one
US Eastern time in the quotation itself; the verifier reads no time from the rest of the
copy. A quotation with two dates or two times is refused. The `record_digest` is the
symbol-aware digest of the flagged split row; the `replacement_digest` is the content
digest of the completed event row (the notice filled in). The snapshot applies it in the
same process, stores the completed row and lists it in the acceptance report; the guarded
run reads only the snapshot. Check 11 then judges the completed row with the known-terms
rule: a date-only notice on the decision session is still not known before the next open.
Any other use of `supply_missing_fact` stops the check. Schema-7 example with placeholder values:

```toml
[[entry]]
kind = "supply_missing_fact"
record_digest = "sha256:<64 hex digits of the flagged split row>"
source_url = "https://issuer.example/split-notice"
independent_source = "issuer split notice, retrieved 2026-12-08, saved copy sha256:<64 hex digits>"
reviewer = "<reviewer name>"
replacement_digest = "sha256:<64 hex digits of the completed event row>"
author = "<author name>"
announced_on = "2005-05-25"
announcement_evidence_kind = "date_only"
quoted = "San Francisco, May 25, 2005 — Barclays Global Investors announces a three-for-one split of the iShares MSCI Emerging Markets Index Fund (EEM)."
```

A `correct_fact` resolution corrects the `close` of one regular bar that carries a
check-3 large-move flag. It needs two independent sources on different hosts. Each
source has a structured `source_url` through the shared validator, a saved copy under
`acceptance/` with its SHA-256, a `quoted` passage that occurs in the copy, and a real
retrieval date. One fact per quotation: the quotation must state exactly one number, and
it must equal the corrected close to the cent. The number must be complete in the saved
copy: the text just outside the quotation must not extend it (no digit, and no decimal
point joined to a digit). A final sentence period or comma is allowed. A quotation with
no number or with two or more numbers, such as a full open-high-low-close row, is refused.
Both sources must give the same corrected close to the cent. The corrected close must lie
within the bar's low and high. It changes no other field. The `record_digest` is the
symbol-aware digest of the flagged bar; the `replacement_digest` is the content digest of
the corrected bar. The reviewer is not the author. The snapshot applies it in the same
process, runs every check on the corrected rows, stores the corrected bar and lists the
correction (old value, new value, both sources) in the acceptance report. Because two
independent sources agree, the corrected bar counts as confirmed for check 3; any other
issue the corrected rows raise needs its own resolution. The guarded run reads only the
snapshot. Any other use of `correct_fact` stops the check. Schema-7 example with placeholder values:

```toml
[[entry]]
kind = "correct_fact"
record_digest = "sha256:<64 hex digits of the flagged bar>"
source_url = "https://issuer-one.example/close"
independent_source = "issuer one close notice, retrieved 2026-12-08, saved copy sha256:<64 hex digits>"
quoted = "The shares closed at $23.34."
source_url_2 = "https://issuer-two.example/close"
independent_source_2 = "issuer two close notice, retrieved 2026-12-08, saved copy sha256:<64 hex digits>"
quoted_2 = "The closing price was $23.34."
corrected_close = "23.34"
replacement_digest = "sha256:<64 hex digits of the corrected bar>"
reviewer = "<reviewer name>"
author = "<author name>"
```

### Manual snapshot recovery runbook

Follow these steps when `trada fetch snapshot` refuses because the target snapshot folder already exists. The refusal does not print the target number. Stop immediately on any command error, nonzero exit, incomplete scan or disagreement.

Operational limits for restores:

- Never perform a restore while `trada fetch snapshot` or any research command runs.
- After every restore, verify that `ledger/` is readable and writable by the owner (for example mode `0700`) before the next command.

1. Stop all other writers. Confirm that no other `fetch`, research command, backup restore or scheduled job is running. Stop if any writer is active or uncertain.
2. Take the exclusive allocation lock on `TRADA_RESEARCH_DIR` and open a locked shell. Stop if this command exits nonzero (the lock is busy) or fails. Run steps 3 to 6 inside this shell, then exit it in step 7. The shell flags and `|| exit 1` end the shell on any failed command, release the lock and stop the procedure.

```sh
flock -n "$TRADA_RESEARCH_DIR" bash -o errexit -o nounset -o pipefail
```

3. Find the target number `<n>` inside the lock. Run `trada research verify` first to verify the ledger chain and reports. Then print the `vintage_accepted` receipt numbers from `$TRADA_RESEARCH_DIR/ledger/run-ledger.jsonl`. Confirm that the printed numbers are contiguous `1..k` and set `<n>` to `k + 1`. For zero `vintage_accepted` receipts, set `<n>` to `1`. Confirm that `snapshots/vintage-<n>` is a real directory and not a symbolic link.

```sh
trada research verify || exit 1
python3 -c '
import json, os, pathlib
p = pathlib.Path(os.environ["TRADA_RESEARCH_DIR"]) / "ledger" / "run-ledger.jsonl"
for line in p.read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    rec = json.loads(line)
    if rec.get("type") == "vintage_accepted":
        print(repr(rec.get("data", {}).get("number")))
' || exit 1
test -d "$TRADA_RESEARCH_DIR/snapshots/vintage-<n>" || exit 1
test ! -L "$TRADA_RESEARCH_DIR/snapshots/vintage-<n>" || exit 1
```

4. Check every committed vintage list on `origin/main` and verify the target registration. Run these commands from any folder of the checkout. Fetch `main` explicitly, pin `MAIN`, list every `prereg/*.vintages.toml` in that commit, and read each file with `git show`. Stop if any list in `origin/main` or any `vintage_accepted` receipt in `ledger/run-ledger.jsonl` names `<n>`. Then compare the registration id in `snapshots/vintage-<n>/report.json` with the registration of the ledger genesis record. Stop if they differ or if either cannot be read. Never move a folder named by any committed list or receipt, or owned by another registration.

```sh
git fetch origin refs/heads/main:refs/remotes/origin/main || exit 1
MAIN=$(git rev-parse --verify 'refs/remotes/origin/main^{commit}') || exit 1
PREREG_ENTRIES=$(git ls-tree --full-tree --name-only "$MAIN" -- prereg/) || exit 1
while IFS= read -r path; do
    case "$path" in
        prereg/*.vintages.toml)
            printf '=== %s ===\n' "$path" || exit 1
            git show "$MAIN:$path" || exit 1
            ;;
    esac
done <<< "$PREREG_ENTRIES" || exit 1
python3 -c '
import json, os, pathlib, sys
research = pathlib.Path(os.environ["TRADA_RESEARCH_DIR"])
ledger_path = research / "ledger" / "run-ledger.jsonl"
report_path = research / "snapshots" / "vintage-<n>" / "report.json"
lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
if not lines:
    sys.exit("ledger has no genesis record")
genesis = json.loads(lines[0])
if not isinstance(genesis, dict) or genesis.get("type") != "genesis":
    sys.exit("first ledger record is not genesis")
genesis_data = genesis.get("data")
genesis_reg = genesis_data.get("registration") if isinstance(genesis_data, dict) else None
report = json.loads(report_path.read_text(encoding="utf-8"))
report_reg_obj = report.get("registration") if isinstance(report, dict) else None
report_reg = report_reg_obj.get("id") if isinstance(report_reg_obj, dict) else None
if not isinstance(genesis_reg, str) or not genesis_reg:
    sys.exit("cannot read ledger genesis registration")
if not isinstance(report_reg, str) or not report_reg:
    sys.exit("cannot read target report.json registration")
if report_reg != genesis_reg:
    sys.exit(f"registration mismatch: report={report_reg!r} genesis={genesis_reg!r}")
print(f"registration matches: {genesis_reg}")
' || exit 1
```

5. Scan for symbolic links and hard links. Check the whole research folder for any symbolic link with `find "$TRADA_RESEARCH_DIR" -type l`. Scan all of `snapshots/` for regular files with a link count above 1. Each scan must exit 0 and print nothing. Any output or nonzero exit stops the shell.

```sh
test ! -L "${TRADA_RESEARCH_DIR%/}" || exit 1
SYMLINKS=$(find "$TRADA_RESEARCH_DIR" -type l) || exit 1
test -z "$SYMLINKS" || exit 1
HARDLINKS=$(find "$TRADA_RESEARCH_DIR/snapshots" -type f -links +1) || exit 1
test -z "$HARDLINKS" || exit 1
```

6. Move the target folder to a new archive path under `$TRADA_RESEARCH_DIR/abandoned-snapshots`. Require `abandoned-snapshots` to be a real directory directly in `TRADA_RESEARCH_DIR` on the same file system, not a link. Never delete the folder. Read the UTC timestamp and the source inode into variables and confirm both are non-empty before the move. Move with `mv -T -n` and verify the moved inode after the move.

```sh
ARCHIVE="$TRADA_RESEARCH_DIR/abandoned-snapshots"
test ! -L "$ARCHIVE" || exit 1
mkdir -p "$ARCHIVE" || exit 1
test -d "$ARCHIVE" || exit 1
test ! -L "$ARCHIVE" || exit 1
SRC="$TRADA_RESEARCH_DIR/snapshots/vintage-<n>"
SRC_DEV=$(stat -c %d "$SRC") || exit 1
test -n "$SRC_DEV" || exit 1
ARCHIVE_DEV=$(stat -c %d "$ARCHIVE") || exit 1
test -n "$ARCHIVE_DEV" || exit 1
test "$SRC_DEV" = "$ARCHIVE_DEV" || exit 1
TS=$(date -u +%Y-%m-%dT%H%M%SZ) || exit 1
test -n "$TS" || exit 1
DST="$ARCHIVE/vintage-<n>-$TS"
test ! -e "$DST" || exit 1
test ! -L "$DST" || exit 1
INODE_BEFORE=$(stat -c %i "$SRC") || exit 1
test -n "$INODE_BEFORE" || exit 1
mv -T -n "$SRC" "$DST" || exit 1
test ! -e "$SRC" || exit 1
test ! -L "$SRC" || exit 1
INODE_AFTER=$(stat -c %i "$DST") || exit 1
test -n "$INODE_AFTER" || exit 1
test "$INODE_BEFORE" = "$INODE_AFTER" || exit 1
```

7. Exit the locked shell with `exit` to release the allocation lock. Stop if any earlier step failed or exited nonzero. Then run `trada fetch snapshot` again.

### The vendor credential and the data host

The paid-plan credential is read from the environment variable `EODHD_API_TOKEN`. The
code holds no key. The owner keeps the key in a private env file and passes it to the
fetch container with `--env-file` only; the file is never committed, printed or logged.

The data host is fixed in code (`eodhd.com`, one data host). The optional variable
`EODHD_API_URL` names the end-of-day endpoint base. When it is set, the fetch accepts it
only as exactly `https://eodhd.com/api/eod` (an optional trailing slash is allowed); any
other value refuses the fetch with an error that does not print the key. When it is
absent, the fixed host is used. Dividends and splits keep their own fixed paths
(`/api/div/`, `/api/splits/`) on the same host. A request URL carries the credential as
`api_token`; no log, error, report, ledger record or exception text prints the key or the
full request URL.

### The SME PASS step and the owner commit

The acceptance report names the checked snapshot digest, the approved build and
registration, the field evidence with its per-field references, and one proposed
registered close form. Whether the cited vendor definitions cover all three fields for
the whole registered range (2005-01-03 through 2026-12-04), and which close form applies,
is a human judgement. The SME reviews the report and records PASS in a review note. The
owner commits only the vintage and report digests named in that PASS, as
`prereg/<id>.vintages.toml` (commit 4), for example `prereg/base-trend-001.vintages.toml`.
Only then can the guarded real-data run use the accepted vintage. The guard requires the
matching committed entry, snapshot, report and `vintage_accepted` record before a run.

### The registration id

Every fetch command, the real backtest and `research init` select the registration files
by the registration id. Set `TRADA_REGISTRATION` (or `trada fetch --registration <id>`).
The code has no default id. The id gives the 6 file names: `<id>.toml`,
`<id>.evidence.md`, `<id>.resolutions.toml`, `<id>.approval.toml`, `<id>.build.toml` and
`<id>.vintages.toml`. The `--prereg` file of the backtest must have the id as its stem.

### Base-trend-002 (schema 8): the order of the acceptance

A schema-8 registration names no vendor. The adapter gives the source, the plan, the
terms version and the vendor hosts; an empty vendor host list stops the check. The field
evidence has schema `trada/field-evidence/2`: it names its source, the Kibot files with
their receipts (`second_source`) and the reference counts file (`reference_counts`,
information only). It has no `close_form`.

`fetch check` and `fetch snapshot` compare each vendor bar with the unadjusted Kibot
file of its symbol (check 12, limit 100 bps relative to Kibot, open and close). They
also check the fixed EEM close of 23.34 USD on 2008-10-28 on the final rows. The
acceptance report has schema `trada/acceptance/3`, with the blocks `fixed_close`,
`second_source_check` and `reference_counts`. The quotations and prices of the check-12
entries and of the split notices are in private files `<research>/acceptance/<sha>.json`
(schema `trada/quotation/1`). The public entry names its file in `quotation_sha256`.

At acceptance, `fetch snapshot` writes `bound_bars` in the private `vintage_accepted`
ledger record: one row for each bar with a raw check-12 finding or a correction,
holding `delivered_bar_digest` and the second-source open and close pair (or `null`).
The guard reads the ledger once, opens no second-source file, and recomputes the raw
findings, visible check-12 issues, delivered bar digests, and correction joins from the
snapshot, the report, and `bound_bars`. No command, log, or error message prints a
price from `bound_bars` or from a delivered bar. These checks prove that the report is
consistent with the stored comparison, not the history of the ledger: a full ledger
rewrite can add or remove a joined check-12 gap when the committed entry names check 3,
but it cannot change any price that a run uses.

### Base-trend-002 (schema 8): private quotation files

A schema-8 entry holds no quotation and no price. It names 1 private file
`<research>/acceptance/<sha256>.json` in `quotation_sha256`. Placeholder example of a
check-12 confirmation file:

```json
{"schema": "trada/quotation/1",
 "finding_digest": "sha256:<64 hex digits of the raw check-12 finding>",
 "field": "close",
 "quotations": [{"copy_sha256": "<64 hex digits of the saved copy>",
                 "quoted": "<the number as the copy states it>",
                 "cell": {"kind": "column_header", "label": "Close"}}],
 "attestation": {"reviewer": "<reviewer name>", "field": "close",
                 "share_basis": "<the share basis>", "share_multiplier": "1"}}
```

- The cell record is `column_header` or `key` with a `label`, or `filing` with a
  `heading` and a `period`. The record must occur in the saved copy and name the field.
- A correction file holds 2 quotations and a `replacement` value in cents. Prices are
  compared to the cent with 1 rule: half-up.
  If the replacement equals the delivered value, use `confirm_reported_value` because
  preview and snapshot refuse an unchanged correction with exit code 64.
- A split-notice file holds `"field": "split_notice_date"` and
  `"notice": {"copy_sha256": ..., "heading": ..., "quoted": ..., "effective_quoted": ...}`.
  See "Split notices" below.
- A check-12 entry names the raw finding digest. A refused preview prints the raw digests
  of each check-12 finding that remains, also after a correction of the other field.

Do the acceptance in this order (draft 1.5, steps 6 to 8):

1. Run the preview `trada fetch check`. It must pass.
2. Run `trada fetch snapshot`. It writes the snapshot and its acceptance report and
   prints the vintage digest and the acceptance report digest.
3. The SME names both digests in the PASS note (item 12).
4. Only then does the owner commit `prereg/base-trend-002.vintages.toml` (commit 4).

### Base-trend-002 (schema 8): split notices

A `supply_missing_fact` entry supplies the notice date (`announced_on`) of 1 split. Its
private file quotes the saved copy of the notice. The code reads the saved copy 2 times
as bytes and verifies its SHA-256 on each read. The evidence check uses the first read.
Each notice check uses the second read, so all notice checks see the same verified bytes.
It does not translate line endings. A CR LF copy needs `\r\n` in each quotation.

The saved copy decides the form of the heading:

- **Exchange memo.** Remove a byte order mark and white space at the start of the copy.
  If the text then starts with `SERIES ADJUSTMENT` in any letter case, the copy is a memo.
  A memo must pass rule H2:
  - `heading` is `SERIES ADJUSTMENT`, 1 space, the memo number (such as `1234-56`) and 1
    line break. The heading states no date.
  - The UTF-8 bytes of `heading` + `quoted` are the first bytes of the saved copy.
  - H2 refuses `quoted` when it holds any non-ASCII character.
  - `quoted` starts with a valid notice date. This opening date is the only notice date.
    H2 fails closed: after it, `quoted` holds no 4-digit year 19xx or 20xx and no digit
    groups joined by `/`, `-` or `.` (such as `7/21`, `07.21` or `2008-07`). So it states
    no other date, also not the same date again. "3 for 1" is allowed. The heading and H1
    are not part of this rule. Then come 1 or 2 line breaks, the fund name with
    the symbol of the flagged fund in brackets, 1 line break and the split line. The split
    line holds the word `split`. The fund name and the split line hold no bracket and no
    other upper-case token, such as a second symbol.
  - The split line ends at a line break or at the end of the copy. A cut line is refused.
- **Other notices (rule H1).** The heading names the notice, with a word such as `split`,
  `notice` or `release`. The heading is directly before the quotation in the saved copy.

For both forms, the heading and the quotation are checked as 1 passage. It must state
exactly 1 date, the notice date, and name no other document (such as a prospectus) and no
other event date (such as a record date).

`effective_quoted` is a passage of the same saved copy. It gives the effective date of the
split in 1 of 2 forms:

- **E1.** It names the start of split-adjusted trading, with the words `split`,
  `adjusted` and `trading`.
- **E2.** The whole passage is the exchange ex-date sentence, for example
  `Ex-distribution date for the stock split will be Thursday, July 24, 2008.` The label is
  `Ex-date` or `Ex-distribution date` in any letter case. The rest has the exact words
  `for the [stock] split is` or `will be`, an optional weekday and the date, then a final
  period. The sentence can wrap at 1 line break. A weekday must be the weekday of the
  date: "Monday, July 24, 2008" is refused, because that date is a Thursday.

The passage must give exactly 1 full date with a 4-digit year and no other numbers or
times. Use a full English month name, as in "July 24, 2008" or "24th July 2008". The
effective date must equal the ex-date of the flagged split. So a notice of 1 split cannot
clear another split of the same fund. The notice date is earlier than the ex-date. Check 11
then judges the completed split row with this notice date: the split must be known before
the open of its ex-date.

**Check 13: the split ratio in prices.** For each split on or before the cutoff, the code
compares the raw open of the ex-date `e` with the raw close of the session before `d`:
`abs(F x open[e] / close[d] - 1)` must not be above the registered `return_flag` (0.20).
`F` is the split factor `new / old`. The code compares exact products, with no division:
`abs(new x open[e] - old x close[d]) > return_flag x old x close[d]` refuses. So a
deviation of exactly 0.20 passes for each ratio, also 1-for-3 or 4-for-3. The bars of `d` and `e` must be regular with a finite, positive
close and open. 2 splits of 1 fund on 1 date are refused. No entry clears check 13. A
refusal prints `split <SYMBOL> <ex-date>: ...`. When an applied entry supplied the notice
of the split, a second line names it: `resolution <digest> in <id>.resolutions.toml, entry_digest
<digest>, copy_sha256 <digest>`. The guard gives the same lines and names only an entry
that matches the accepted supply. A stale entry is refused on its own line and is never
named as the supply.

Check 13 is a gross check. It does not prove the factor: a wrong factor of 2.5 for a true
3-for-1 split can pass. It does not prove the notice or what was known at the close of `d`.
A true split with an overnight move above 0.20 is refused.

**The reviewer duties.** The code reads the form of a notice, not its meaning. Before the
reviewer signs an entry, the reviewer must verify in the saved copy:

1. The notice is about the flagged fund.
2. The notice is about this split, with the delivered split factor.
3. The effective date is the final regular-way ex-date of the split, as the exchange set
   it. It is not a record date, a payment date, an option adjustment date or a
   when-issued date.
4. The notice date is the date the terms were published.

Refuse a disputed, withdrawn, superseded or ambiguous notice or date. Refuse a conflict
also when check 13 passes.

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
- `later_files`: one entry for each raw later-session file with `symbol` and `sha256`
  (of the file bytes) only. The later content is never parsed.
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
- The guard reads each snapshot file one time, hashes those bytes and builds the
  History from the same bytes. The runner never opens a snapshot; every run and report
  uses that one verified History.
- A later reader may fall back to its own vendor call when the cache is missing,
  stale or unknown, and must log the source of each fallback value. A fallback
  value can never supply a certified base signal and can never enter a research
  snapshot.