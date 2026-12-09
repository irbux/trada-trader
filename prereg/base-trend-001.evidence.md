# base-trend-001 evidence

Registration: `base-trend-001.toml`. Strategy `trend_rank`, version 1.
This file holds the evidence for the pre-registration of trada-0004, part A.
It is public (owner decision Q15, 2026-12-09). It holds no price data and no CUSIP number.
The `implementer_qoder` role collected the issuer documents of A.2 on 2026-12-09.
The SME checks this evidence after commit 1.

All web documents below were retrieved on 2026-12-09. Each row gives the URL, the
SHA-256 of the downloaded file, and the exact fact taken from it. The downloaded
files are kept outside git, in this worktree under `downloads/prereg-evidence/`
(a git-ignored folder). The local file name is given so the SME can open the same bytes.

## 1. The 9 fixed mandates and the chosen funds

The mandates are fixed before any test. The asset classes were chosen in 2026 with
general knowledge of market history. This is a retrospective choice. The trial count
does not correct it.

| No. | Mandate | Fund | Fund inception | Why it is the earliest eligible fund |
|---|---|---|---|---|
| 1 | US large-cap equities | SPY | 1993-01-22 | It is the first US-listed ETF. |
| 2 | US small-cap equities | IJR | 2000-05-22 | IJR and IWM both started on 2000-05-22. IJR is first in alphabetical order. |
| 3 | Developed equities outside the US and Canada | EFA | 2001-08-14 | It is the only fund on the roster that covers the mandate. |
| 4 | Emerging-market equities | EEM | 2003-04-07 | It is the only fund on the roster that passes the breadth criterion. |
| 5 | US real estate (sector index) | IYR | 2000-06-12 | ICF, RWR and VNQ have later inception dates (section 8). |
| 6 | US Treasury bonds, 7 to 10 years | IEF | 2002-07-22 | It is the only fund on the roster for the mandate. |
| 7 | US Treasury bonds, 20+ years | TLT | 2002-07-22 | Same. |
| 8 | USD investment-grade corporate bonds | LQD | 2002-07-22 | Same. |
| 9 | Gold (physically backed trust) | GLD | 2004-11-18 | Same. The second gold trust entered the SEC list after 2004-12-15. |

Reference data, not traded: SHV (short US Treasury bills, inception 2007-01-05) as the
risk-free proxy. SPY is also the benchmark. SHV is exempt from the 2005 coverage check.

## 2. Fund rule (from the SME)

1. Use US-listed, unlevered, long index ETFs with the stated broad mandate.
2. Exclude active funds, style subsets, inverse funds and single-country international funds.
3. Allow a US real-estate sector index ETF for real estate. Allow a physically backed, unlevered, US-listed gold trust for gold.
4. Developed equities means developed markets outside the US and Canada. Corporate bonds means USD investment-grade corporate bonds.
5. Choose from products that were listed and tradable on 2005-01-03, including funds that closed later.
6. Take the earliest fund inception. Inception means the inception of the listed ETF share class, not of an older share class of the same fund. For equal dates, take the ticker that is first in alphabetical order, as used on 2005-01-03.
7. Diversified commodity futures products are excluded.
8. A missing eligible fund is never replaced with a surviving fund for convenience.
9. The later survival or liquidation of a fund never enters the selection.

## 3. Breadth criterion (from the SME, word for word)

"The benchmark represents the stated market segment without restricting membership to a particular listing venue or depositary-receipt program. Reject an equity benchmark whose eligible universe is limited to depositary receipts on a particular venue, to a region within the mandate, or to the most actively traded names as its defining objective. An ordinary liquidity eligibility screen or a fixed constituent count alone does not disqualify an index. Apply each test within its registered mandate."

This criterion selects EEM for mandate 4 and rejects ADRE (section 7).

## 4. Facts the owner must see

- IYR is a sector exposure. EFA excludes Canada. GLD holds bullion through a trust.
- IEF and TLT give Treasury duration 2 of the 9 places in the ranking.
- IJR and IWM track different indexes. The S&P SmallCap 600 has an earnings rule for new members. The Russell 2000 has none. The tie rule is alphabetical and does not use this property.

## 5. Roster source: the SEC Official List of Section 13(f) Securities

The roster is a **reconstruction around 2005-01-03**. It is not a roster of that exact day.
The source is free and official. The SEC publishes one list for each quarter since 1996.
The SME accepts the 2 lists, the ticker evidence and the issuer filings as the free basis
for the choice of the 9 funds.

| List | As of | URL | SHA-256 |
|---|---|---|---|
| 2004 Q4 | 2004-12-15 | https://www.sec.gov/divisions/investment/13f/13flist2004q4.pdf | `49a6f6d5d4f986817b8c30e1e1185b11505934514286581f7d51b9997ab8bdc6` |
| 2005 Q1 | 2005-03-15 | https://www.sec.gov/divisions/investment/13f/13flist2005q1.pdf | `99bf21172eb7b29d917da664ef0343ff35189b305e17c906f8eacbb294a821de` |

Both hashes were confirmed again by the implementer on 2026-12-09 against the downloaded
files (`sec-13flist2004q4.pdf`, `sec-13flist2005q1.pdf`). They equal the hashes in the design note.

What the lists show and what they do not show:

- A Section 13(f) security is an equity security admitted to trading on a national securities exchange or quoted on Nasdaq (Rule 13f-1(c)). One file covers the NYSE, the American Stock Exchange and Nasdaq.
- Each list marks a security as ADDED or DELETED against the list before it.
- The list of 2004-12-15 has 152 live fund rows from 16 issuers and 1 deleted row.
- Cross-check: the Investment Company Institute counts 151 ETFs at the end of 2004 (2005 Fact Book, page 21, https://www.ici.org/pubfile_pdf/2005_factbook.pdf#page=21 ; the SME verified this source). The 152 rows less the gold trust are 151. The numbers agree. This is not a proof.
- Between the 2 lists no fund row was deleted. 9 rows were added: one gold trust, one iShares social index fund and 7 PowerShares funds. None can win a mandate. The gold trust is later than GLD.
- The list of 2005-03-15 can support that a fund of the list of 2004-12-15 was still eligible in January 2005. A name screen and 2 quarterly lists cannot prove that the roster of the exact day is complete.
- The lists hold no ticker, no primary exchange and no inception date. Funds were matched by issuer name and short description. Inception dates come from issuer pages and filings (section 8).
- The lists carry a copyright notice for CUSIP numbers and descriptions. This file cites the lists by address and hash only. It copies no CUSIP number and no row.
- The lists before 2004 are scanned pages. Their text layer has reading errors. The quarter of first appearance is reliable only when a person reads the page.

The paid option (NYSE Daily TAQ Master File of 2005-01-03, product `EQY_US_ALL_REF_MASTER_20050103`)
was not bought. The SME sees no present reason to buy it. It comes back only if a specific
unresolved candidate could displace a chosen fund.

## 6. All candidates by mandate, with the tests applied

"List" means the quarter in which the row first appears in the SEC lists that the architect
read (1999 to 2005). The first appearance on a list is not a launch date. It only bounds the date.

| Mandate | Fund | Test result | First on the SEC list |
|---|---|---|---|
| 1 | SPY (S&P 500) | **chosen**: first US ETF, inception 1993-01-22 | before 1999 |
| 1 | DIA, IVV, IWB, IWV, IYY, OEF, ISI, RSP, VV, VTI, Fortune 500, NYSE 100, NYSE Composite, Morningstar Large Core | eligible, later than SPY | 1999 to 2004 |
| 1 | large-cap growth and value funds (iShares, streetTRACKS, Vanguard), dividend fund, "Dynamic" funds | style subset or not a plain index | not needed |
| 1 | QQQQ, ONEQ, mid-cap funds, extended market fund, sector funds | not the mandate | not needed |
| 2 | IJR (S&P SmallCap 600) | **chosen by the tie rule**, inception 2000-05-22 | 2nd quarter 2000 |
| 2 | IWM (Russell 2000) | eligible, same inception, second in the alphabet | 2nd quarter 2000 |
| 2 | Morningstar Small Core (iShares), Vanguard Small-Cap VIPERs (VB) | eligible, later | 2004 |
| 2 | 6 small-cap growth and value funds | style subsets | not needed |
| 3 | EFA (MSCI EAFE) | **chosen**, inception 2001-08-14 | 3rd quarter 2001 |
| 3 | Europe 350, euro zone, Pacific without Japan, STOXX 50, EURO STOXX 50, BLDRS Europe 100, BLDRS Asia 50 | rejected: a region within the mandate | not needed |
| 3 | BLDRS developed markets 100 | rejected: limited to a depositary-receipt program | 4th quarter 2002 |
| 3 | S&P Global 100, global titans, 5 global sector funds | not the mandate: they hold US stocks or one sector | not needed |
| 3 | TOPIX 150 and the 15 developed single-country funds | single-country | not needed |
| 4 | EEM (MSCI Emerging Markets) | **chosen**, inception 2003-04-07 | 2nd quarter 2003 |
| 4 | ADRE (BLDRS emerging markets 50 ADR) | rejected by the breadth criterion (section 7) | 4th quarter 2002 |
| 4 | Latin America 40 | rejected: a region within the mandate | not needed |
| 4 | Brazil, Mexico, Malaysia, South Korea, Taiwan, South Africa, 2 China funds | single-country | not needed |
| 5 | IYR (Dow Jones US Real Estate) | **chosen**, inception 2000-06-12 | 3rd quarter 2000 |
| 5 | ICF (Cohen & Steers Realty Majors) | eligible, later (inception 2001-01-29) | 1st quarter 2001 |
| 5 | RWR (Wilshire REIT) | eligible, later (inception 2001-04-23) | 2nd quarter 2001 |
| 5 | VNQ (REIT VIPERs) | eligible, later (ETF share inception 2004-09-23) | 4th quarter 2004 |
| 6, 7 | IEF, TLT | **chosen**, inception 2002-07-22 | 3rd quarter 2002 |
| 6, 7 | Treasury 1 to 3 years, inflation-linked, aggregate | not the mandate | not needed |
| 6, 7 | 4 Treasury FITR funds (ETF Advisors) | on the lists of the 1st and 2nd quarter of 2003 only; not listed on 2005-01-03 | 1st quarter 2003 |
| 8 | LQD | **chosen**, the only fund | 3rd quarter 2002 |
| 9 | GLD | **chosen**, the only fund on 2004-12-15 | 4th quarter 2004 |

## 7. ADRE and its rationale

ADRE is the BLDRS Emerging Markets 50 ADR Index Fund. It is kept in the evidence with the
reason for its rejection. Its liquidation in 2023 has no effect on the decision.

The 2004 prospectus (section 8, `adre-2004-prospectus.txt`) describes the index word for word:
"The BNY Emerging Markets 50 ADR Index includes 50 component Depositary Receipts as of
September 30, 2003 representing the securities issued by 50 of the most actively traded
companies from the international and emerging markets having a free-float market
capitalization ranging from approximately $900 million to $20 billion."

The breadth criterion rejects ADRE for 2 properties: it is limited to depositary receipts,
and to the most actively traded names as its defining objective. EEM passes the criterion.
If the owner rejects the breadth criterion, the rule selects ADRE, and the terminated-fund
rule and its proceeds become active code. The project does not test both funds to choose.

Dates in the prospectus: the Initial Date of Deposit for each BLDRS fund was 2002-11-08.
Trading on Nasdaq commenced 2002-11-13. The design note uses 2002-11-13 for ADRE; that is
the trading-commencement (listed inception) date. The two dates differ by 5 days. Neither
date changes a winner: the breadth criterion rejects ADRE regardless of its date, and both
dates are earlier than EEM (2003-04-07). The implementer records both dates here for transparency.

## 8. Issuer documents for the contenders (A.2)

Each document below is an issuer or listing document for a contender whose date or ticker
could change a winner. The exact fact taken from each is given. All retrieved 2026-12-09.

| Fund | Fact taken from the document | Local file | SHA-256 |
|---|---|---|---|
| IJR | Inception May 22, 2000; ticker IJR; name iShares Core S&P Small-Cap ETF | `ijr.html` | `3adfa7bda65a45ef974a120abcbfb3d6ba70aa43536ee33ddb7e30da83f1d0d0` |
| IWM | Inception May 22, 2000; ticker IWM; name iShares Russell 2000 ETF | `iwm.html` | `59dcf9400a111bd222eb3fb3a4481b41a32f6bc8360f4c573fc317638cb89ad6` |
| IYR | Inception Jun 12, 2000; ticker IYR; name iShares U.S. Real Estate ETF | `iyr.html` | `57c63c737621d91839a389100c0816170e3e58b4060190d06abcf9c8c8cac43d` |
| ICF | Inception Jan 29, 2001; ticker ICF; name iShares Select U.S. REIT ETF; benchmark Cohen & Steers Realty Majors Index | `icf.html` | `c9631affb39ac6795d7c4c73478e1c61c577d42aa7032fa237a84614db398f35` |
| RWR | Fund inception Apr 23, 2001; ticker RWR; name SPDR Dow Jones REIT ETF | `rwr.html` | `2ff64d278b240530c4f6e47a63084790aa67afc6b05de13a33032d64ff4fe843` |
| EEM | Inception Apr 07, 2003; ticker EEM; name iShares MSCI Emerging Markets ETF | `eem.html` | `3cb567eb3974d8dacc0ecfd00b5b922589a7cf5fbb8e6323667f6c364c1967da` |
| SPY | Inception Jan 22, 1993; ticker SPY; name SPDR S&P 500 ETF Trust | `spy.html` | `0acbe51c58fe7bc91a7a91dabfb1274f185e64f1ababe4db70bb189ce38126e1` |
| ADRE | Initial Date of Deposit 2002-11-08; Nasdaq trading commenced 2002-11-13; index = 50 most actively traded depositary receipts (section 7) | `adre-2004-prospectus.txt` | `d61ec0b6ab253f69cfc2f0916e5e06a28f388b2e713ceac560b1944c86916487` |
| VNQ (mandate 5 VIPER) | REIT VIPER Shares inception September 23, 2004; AMEX trading symbol VNQ; the fund's Investor Shares inception is May 13, 1996 (older share class) | `vanguard-2004-497.txt` | `9da2316ae9311a04c84464e17e2d8afed6a55c414ec8b3d876ff546aa7e606c0` |
| VV (mandate 1 VIPER) | ETF inception January 27, 2004; ticker VV; name Vanguard Large-Cap ETF | `vanguard-vv-factsheet.pdf` | `a64c5325512e7d1022ccb3c9695c92f1af05ecfaa36dcc6ce86861f5836878a1` |
| VTI (mandate 1 VIPER) | ETF inception 2001-05-24; ticker VTI; name Vanguard Total Stock Market ETF | `vanguard-vti-factsheet.pdf` | `0023c21e81aae5578890497e997e1f1c4bc3362b308567cac56c217c82bfa1f0` |
| VB (mandate 2 VIPER) | ETF inception 2004-01-26; ticker VB; name Vanguard Small-Cap ETF | `vanguard-vb-factsheet.pdf` | `9893b04817470822621e85bb626d7c52c8b8e558f372c7a9d83796012dc3fc9b` |

URLs:

- IJR: https://www.ishares.com/us/products/239774/ishares-core-sp-smallcap-etf
- IWM: https://www.ishares.com/us/products/239710/ishares-russell-2000-etf
- IYR: https://www.ishares.com/us/products/239520/ishares-us-real-estate-etf
- ICF: https://www.ishares.com/us/products/239482/ishares-select-u-s-reit-etf
- RWR: https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-dow-jones-reit-etf-rwr
- EEM: https://www.ishares.com/us/products/239637/ishares-msci-emerging-markets-etf
- SPY: https://www.ssga.com/us/en/intermediary/etfs/funds/spdr-sp-500-etf-trust-spy
- ADRE: https://www.sec.gov/Archives/edgar/data/1169717/000120677404000026/d13918.txt (BLDRS Index Funds Trust, prospectus of 2004-01-30, form 497)
- VNQ: https://www.sec.gov/Archives/edgar/data/734383/000093247104001117/specialized497092004.txt (Vanguard Specialized Funds, REIT VIPER Shares prospectus of 2004-09-23, form 497)
- VV: https://fund-docs.vanguard.com/FA0961.pdf (Vanguard Large-Cap ETF factsheet, as of 2021-06-30)
- VTI: https://workplace.vanguard.com/iippdf/pdfs/FS970R.pdf (Vanguard Total Stock Market ETF factsheet, as of 2026-09-30)
- VB: https://fund-docs.vanguard.com/F0969.pdf (Vanguard Small-Cap ETF factsheet, as of 2026-09-30)

Notes on the documents:

- The iShares pages give the inception in the "Fund Inception" field and the launch-date datapoint. Both agree for each fund. The ticker is the fund's alternate name and identifier.
- ICF is now named "iShares Select U.S. REIT ETF". It was the iShares Cohen & Steers REIT ETF. The ticker ICF and the inception 2001-01-29 are unchanged. The benchmark is the Cohen & Steers Realty Majors Index.
- RWR is now named "SPDR Dow Jones REIT ETF" (State Street). It was the SPDR Dow Jones Wilshire REIT ETF. The ticker RWR and the inception 2001-04-23 are unchanged.
- The Vanguard VIPER documents give the inception of the ETF share class, not of the older mutual fund share class. The REIT VIPER prospectus states this directly: the VIPER Shares inception is 2004-09-23, while the fund's Investor Shares inception is 1996-05-13. The VV, VTI and VB factsheets are ETF factsheets and give the ETF inception (2004-01-27, 2001-05-24, 2004-01-26).
- A separate Vanguard summary prospectus confirms that VTI is "an exchange-traded share class of Vanguard Total Stock Market Index Fund" (https://www.sec.gov/Archives/edgar/data/36405/000003640526000197/f44849d1.htm , local `vti-prospectus.htm`, SHA-256 `3d5e8470898a4a195f8682ce2b824f7f3dac73f4d98a0da30c6a53b4fe7ce841`). It states the share-class structure but no inception date.
- Every contender inception is later than the chosen fund of its mandate. The IJR/IWM tie (both 2000-05-22) is confirmed; the alphabetical tie rule selects IJR. No document shows a date or ticker that changes a winner.

## 9. Terminated and changed funds (rule from the SME)

- Follow the security through ticker changes and documented reorganizations.
- Record the actual liquidation proceeds or merger consideration. Hold the proceeds in cash until the next scheduled allocation.
- Mark the terminated fund ineligible. Do not add a replacement to the universe.
- Stop on unresolved consideration or on a missing history.
- The complete-bar check applies only up to a documented termination. The code never requires or creates later bars for a closed fund.
- All 9 chosen funds and SHV had a live issuer page on 2026-12-08.

## 10. Fee document (A.4)

- Document: Alpaca Brokerage Fee Schedule. URL: https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf
- Local file: `BrokFeeSched.pdf`. Retrieved 2026-12-09.
- SHA-256: `21891acdc9146b3475436691d094ee9cd6d452ca6153a1b6343f89bc8f94ee43`.
- **Hash result: confirmed.** The downloaded file equals the hash frozen in the registration (A.4). It also equals the hash the architect read on 2026-12-08.
- Revised on November 17, 2026 (stated on page 6).
- Facts taken from the document (page 3, Equities):
  - SEC Transaction Fee: 0.0000206 × trade value, sells only.
  - FINRA Trading Activity Fee (TAF): 0 USD per share, sells only.
  - FINRA Consolidated Audit Trail Fee (CAT): 0.000003 USD per executed equivalent share, buys and sells. NMS Equities: 1 share = 1 executed equivalent share.
  - Commission: 0 USD. Alpaca does not charge commissions except index options trades, the Elite Smart Router under the Alpaca Elite offering, and non-retail order flow (page 1).
- How fees are charged (page 4): "Fees are calculated on the exact executed quantity, including fractional shares, with no rounding of share quantity. Each fee type is aggregated separately at the daily, per-account level. After aggregation, each fee total is rounded up to the nearest cent ($0.01)."

## 11. Calendar

- Name: XNYS. Version: 1. File: `src/trada/data/calendars/xnys-v1.json` (design C.2).
- File SHA-256: `ce1edb44900e482adae86a92acda3bd437912d3810364553411a5108cb5f107d`. This value is pinned in the registration `[calendar] sha256`.
- The calendar is registration data. The coordinator decided on 2026-12-09 that the implementer builds it in commit 1 and pins its hash, because the registration never changes after commit 1. The calendar loader code comes with build step 1.
- Coverage: every regular session from 2005-01-03 to 2027-12-31 (5,785 sessions), the exceptional closures and the early closes. Early closes are at 13:00 America/New_York.
- The implementer built it from the NYSE holiday rules as encoded in `exchange_calendars` 4.13.4 (XNYS), the same library and version the SME used to reproduce the fold dates.

Calendar sources (retrieved 2026-12-09):

| Source | URL | SHA-256 |
|---|---|---|
| exchange_calendars 4.13.4, XNYS definition (holiday rules and exceptional closures) | https://github.com/gerrymanoim/exchange_calendars | `baa39f07163abafcf2800b69edc5d920c3db0a64f8bbb30dc7d522883d0b5bd7` (file `exchange_calendar_xnys.py`) |
| NYSE holiday calendar (published holidays and early closes, 2026 to 2028) | https://www.nyse.com/trade/hours-calendars | `9cba1733336a48af41077fc80015a7990a1e83103fe8a5439315330634b7dfde` (local `nyse-hours-calendars.html`) |

For 2027 the sessions use only the NYSE published holiday list. The implementer confirmed that all 10 NYSE 2027 holidays equal the library's 2027 holidays. No exceptional closure is assumed for 2027.

Exceptional closures in the range (from the NYSE notices, as encoded in the XNYS definition):

| Date | Reason |
|---|---|
| 2007-01-02 | NYSE closed for the funeral of President Gerald Ford |
| 2012-10-29 | NYSE closed for Hurricane Sandy |
| 2012-10-30 | NYSE closed for Hurricane Sandy |
| 2018-12-05 | NYSE closed for the funeral of President George H. W. Bush |
| 2025-01-09 | NYSE closed for the funeral of President Jimmy Carter |

Verification (throwaway script outside git, `downloads/prereg-evidence/build_calendar.py`):

- The session count of each year from 2005 to 2025 equals the T24 counts: 252, 251, 251, 253, 252, 252, 252, 250, 252, 252, 252, 252, 251, 251, 252, 253, 252, 251, 250, 252, 250. All 21 match.
- The frozen range 2005-01-03 to 2026-12-04 has 5,516 sessions (design A.2).
- The 15 training starts and the 15 test starts of A.6, computed from the calendar, equal the registration values. The last test end is 2026-02-20.
- The partial tail 2026-02-23 to 2026-12-04 has 199 sessions (design A.6).
- The T24 test itself comes with build step 1.

## 12. Data source (B.5, owner decision)

- Source: EODHD. Plan: "EOD Historical Data: All World".
- Terms: accepted by the owner at account creation (2026-12-08). The registration needs no vendor reply, no risk-acceptance text and no guard condition for vendor rights.
- The owner buys one paid month when the implementer reaches the download step (A.11 step 5). No data was downloaded for this registration. No price data is in this file.
- Tiingo Power is the conditional fallback. The Tiingo free plan is excluded (no storage allowed).
- Fields: as-traded OHLC, split-adjusted volume, dividend events (announcement date, ex-date, pay date, amount as paid), split events. Adjustment: forward total-return index.

## 13. Alpaca paper asset details (Q31)

The implementer read the asset details of the 9 funds with read-only GET `/v2/assets/{symbol}`
requests to the paper host `paper-api.alpaca.markets` on 2026-12-09. No order was sent. No other
request was made. The keys were read from the environment only. No key, account id or account
number is recorded here.

Retrieval time: 2026-12-09T13:59:25+00:00 (UTC). Local record: `alpaca-assets.json`.

| Symbol | Status | Tradable | Fractionable |
|---|---|---|---|
| SPY | active | true | true |
| IJR | active | true | true |
| EFA | active | true | true |
| EEM | active | true | true |
| IYR | active | true | true |
| IEF | active | true | true |
| TLT | active | true | true |
| LQD | active | true | true |
| GLD | active | true | true |

All 9 funds are tradable and fractionable in the registered mode `fractional`. The registration
check of A.12 (each universe symbol tradable in the mode before commit 1) passes. This matches
the coordinator's check of 2026-12-08 (Q31, Q32 settled). The paper account starts with 300.00 USD
(Q32). The backtest assumes each of the 9 symbols is tradable in the registered mode on every
session; the registration, each report and the certificate state this assumption (A.12).

## 14. Limits of this evidence

- The roster is a reconstruction around 2005-01-03, not a roster of the exact day. A fund listed and delisted between the 2 list dates would not show. No such row was found.
- The lists prove admission to trading. They do not prove a trade on 2005-01-03.
- The fund rows were found with a name screen for the 16 issuers. An ETF of an issuer with another name would be missed. The count of 151 argues against this. It does not prove it.
- The issuer documents confirm the inception dates and tickers of the contenders. They do not prove the complete 2005 candidate roster.
- The web pages are current issuer pages. They can change after retrieval. The SHA-256 values bind the exact bytes read on 2026-12-09.
- No price data was downloaded. No backtest ran. No strategy or fund performance result was read.