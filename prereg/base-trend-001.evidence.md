# base-trend-001 evidence

Registration: `base-trend-001.toml`. Strategy `trend_rank`, version 1.
This file holds the evidence for the pre-registration of trada-0004, part A.
It is public (owner decision Q15, 2026-12-09). It holds no price data and no CUSIP number.
The `implementer_qoder` role collected the issuer documents of A.2 on 2026-12-09.
The SME checks this evidence after commit 1.

**Correction of 2026-12-09.** The SME checked commit `e667d93` and rejected the evidence
only (DOMAIN-REJECT, findings 1 to 8). This file is corrected in a new commit. It agrees
with the "Erratum of 2026-12-09 to A.2" in the design note. The registration, the calendar
data and all source hashes are unchanged and verified. The 9 funds do not change. No
parameter, trial count, risk limit, cost or fold changes. The reviewed commit `e667d93`
stays in the history.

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
- Between the 2 lists no fund row was deleted. **12 fund-share rows were added** (counting fund shares separately from option entries). The December count of 152 live rows is correct, and all 152 live rows carry into March. The 12 additions are listed below with the exclusion of each. None can win a mandate. This corrects the earlier count of 9 (design A.2 erratum item 1).

The 12 fund-share additions between the 2 lists, and why each is excluded:

| Added fund (SEC list description) | Issuer | Exclusion |
|---|---|---|
| COMEX Gold Trust | iShares | A second gold trust, later than GLD. Mandate 9 keeps GLD. |
| KLD Select Social Index | iShares | A social-index screened subset, not a plain broad index. Not the mandate. |
| WilderHill Clean Energy | PowerShares | A sector/thematic fund, not a broad mandate. |
| Dynamic Large Cap Growth | PowerShares | A style subset (growth). |
| Dynamic Large Cap Value | PowerShares | A style subset (value). |
| Dynamic Mid Cap Growth | PowerShares | Mid-cap, not the large-cap mandate; a growth style subset. |
| Dynamic Mid Cap Value | PowerShares | Mid-cap, not the large-cap mandate; a value style subset. |
| Dynamic Small Cap Growth | PowerShares | A style subset (growth). |
| Dynamic Small Cap Value | PowerShares | A style subset (value). |
| Emerging Markets VIPERs | Vanguard | ETF share class first issued 2005-03-04, after the 2005-01-03 cutoff; also later than EEM. |
| European VIPERs | Vanguard | ETF share class first issued 2005-03-04, after the cutoff; also a region within the developed mandate. |
| Pacific VIPERs | Vanguard | ETF share class first issued 2005-03-04, after the cutoff; also a region within the developed mandate. |

The 3 Vanguard additions are the emerging-markets, European and Pacific VIPER share classes
of Vanguard International Equity Index Funds. They appear on printed page 392 (PDF page 394)
of the March list. The Vanguard shareholder report states: "VIPER Shares were first issued on
March 4, 2005, and offered to the public on March 10, 2005." All three miss the 2005-01-03
cutoff. Sources: the March SEC list (hash above, PDF page 394) and the Vanguard International
Equity Index Funds shareholder report for the fiscal year ended 2005-10-31
(https://www.sec.gov/Archives/edgar/data/857489/000093247106000585/intlequityindexfinal.htm ,
local `vanguard-intl-shareholder-report.htm`, retrieved 2026-12-09,
SHA-256 `1f2f20f01cb40ef947ead19cb242bae4272c31ababd2293b0ce97930ff900924`).
The PowerShares CALL and PUT rows on the March list are option entries on these fund shares,
not separate funds, and are not counted.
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
| 1 | DIA, IVV, IWB, IYY, OEF, ISI, RSP, VV, Fortune 500 | eligible large-cap, later than SPY | DIA: 4th quarter 1998; the others: 1999 to 2004 |
| 1 | VTI, IWV | whole-market comparators: they hold mid- and small-cap stocks as well; eligible broad US funds, later than SPY | 1999 to 2004 |
| 1 | NYSE 100, NYSE Composite | **ineligible**: both indexes require an NYSE listing, a listing-venue restriction that the breadth rule excludes (section 3) | 1999 to 2004 |
| 1 | Morningstar Large Core | **ineligible**: a style subset; the core index holds the stocks left after Morningstar classifies growth and value stocks | 2004 |
| 1 | large-cap growth and value funds (iShares, streetTRACKS, Vanguard), dividend fund, "Dynamic" funds | style subset or not a plain index | not needed |
| 1 | QQQQ, ONEQ, mid-cap funds, extended market fund, sector funds | not the mandate | not needed |
| 2 | IJR (S&P SmallCap 600) | **chosen by the tie rule**, inception 2000-05-22 | 2nd quarter 2000 |
| 2 | IWM (Russell 2000) | eligible, same inception 2000-05-22, second in the alphabet | 2nd quarter 2000 |
| 2 | Vanguard Small-Cap VIPERs (VB) | eligible, later (ETF inception 2004-01-26) | 2004 |
| 2 | Morningstar Small Core (iShares) | **ineligible**: a style subset; the core index holds the stocks left after Morningstar classifies growth and value stocks | 2004 |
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

Notes on the corrected classifications (design erratum items 2, 3, 5; SME findings 2, 3, 5, 6):

- **NYSE 100 and NYSE Composite are ineligible.** Both indexes require an NYSE listing. The 2004 iShares NYSE prospectus states: "The NYSE Indexes track the performance of specified NYSE-listed securities." The NYSE U.S. 100 Index "measures the performance of the 100 largest U.S. companies, based on market capitalization, listed on the NYSE." The NYSE Composite "measures the performance of all common stocks, ADRs, real estate investment trusts ... and tracking stocks listed on the NYSE." A listing-venue restriction is excluded by the breadth rule (section 3). SPY still wins mandate 1. Source: iShares NYSE prospectus, 2004 (https://www.sec.gov/Archives/edgar/data/1100663/000119312504052467/d497.htm , local `ishares-nyse-2004-497.htm`, retrieved 2026-12-09, SHA-256 `797b2c379733571710960a40d100e28c156c250d0b2c8ec07be478fab21eca0e`).
- **Morningstar Large Core and Small Core are ineligible.** Each core index holds the stocks left after Morningstar classifies growth and value stocks, so each is a style subset. The 2004 iShares Morningstar prospectus states: "Stocks that are not designated as 'growth' or 'value' securities are designated as 'core' securities." Fund rule 2 excludes style subsets. SPY and IJR still win. VB stays in the later eligible group of mandate 2. Source: iShares Morningstar prospectus, 2004 (https://www.sec.gov/Archives/edgar/data/1100663/000119312504204562/d497.htm , local `ishares-morningstar-2004-497.htm`, retrieved 2026-12-09, SHA-256 `a3887f17a55c28f05520e7b27fa2c776a265aafa49b6036bb1ce032c7c79755c`).
- **DIA's bound is 1998 Q4, separate from the search range.** DIA (DIAMONDS Trust) already appears on the 1998 Q4 SEC list, PDF page 96. That bound is earlier than the 1999-to-2004 search range of the other mandate-1 rows. Source: 1998 Q4 SEC list (https://www.sec.gov/files/divisions/investment/13f/13flist1998q4.pdf#page=96 , local `sec-13flist1998q4.pdf`, retrieved 2026-12-09, SHA-256 `48df8c06226b8465e9c5b71cf3f8580af7d23c34bd6dd1bddcc8ce99ceefd17a`).
- **VTI and IWV are whole-market comparators.** They hold mid- and small-cap stocks as well as large-cap. The VTI factsheet states the fund holds "Large-, mid-, and small-cap equity diversified across growth and value styles." They are broad US funds, not pure large-cap funds. SPY predates them, so no winner changes. The owner can clarify their treatment without using returns to choose a fund.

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
| VTI (mandate 1 VIPER) | ETF inception 2001-05-24; ticker VTI; archived factsheet title "Vanguard Morningstar Total Stock Market ETF" (the shorter "Vanguard Total Stock Market ETF" is an alias) | `vanguard-vti-factsheet.pdf` | `0023c21e81aae5578890497e997e1f1c4bc3362b308567cac56c217c82bfa1f0` |
| VB (mandate 2 VIPER) | ETF inception 2004-01-26; ticker VB; archived factsheet title "Vanguard Morningstar Small-Cap ETF" (the shorter "Vanguard Small-Cap ETF" is an alias) | `vanguard-vb-factsheet.pdf` | `9893b04817470822621e85bb626d7c52c8b8e558f372c7a9d83796012dc3fc9b` |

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
- VTI: https://workplace.vanguard.com/iippdf/pdfs/FS970R.pdf (archived title "Vanguard Morningstar Total Stock Market ETF" factsheet, as of 2026-09-30)
- VB: https://fund-docs.vanguard.com/F0969.pdf (archived title "Vanguard Morningstar Small-Cap ETF" factsheet, as of 2026-09-30)

Notes on the documents:

- The iShares pages give the inception in the "Fund Inception" field and the launch-date datapoint. Both agree for each fund. The ticker is the fund's alternate name and identifier.
- ICF is now named "iShares Select U.S. REIT ETF". It was the iShares Cohen & Steers REIT ETF. The ticker ICF and the inception 2001-01-29 are unchanged. The benchmark is the Cohen & Steers Realty Majors Index.
- RWR is now named "SPDR Dow Jones REIT ETF" (State Street). It was the SPDR Dow Jones Wilshire REIT ETF. The ticker RWR and the inception 2001-04-23 are unchanged.
- The Vanguard VIPER documents give the inception of the ETF share class, not of the older mutual fund share class. The REIT VIPER prospectus states this directly: the VIPER Shares inception is 2004-09-23, while the fund's Investor Shares inception is 1996-05-13. The VV, VTI and VB factsheets are ETF factsheets and give the ETF inception (2004-01-27, 2001-05-24, 2004-01-26).
- Fund titles follow the archived documents (SME finding 5). The archived VTI and VB factsheet titles both include "Morningstar" ("Vanguard Morningstar Total Stock Market ETF", "Vanguard Morningstar Small-Cap ETF"); the shorter names without "Morningstar" are aliases. The 2021 VV factsheet says "Vanguard Large-Cap ETF"; its ticker and inception date agree. The "Morningstar" in the current titles reflects a later index change and does not change the ticker or the ETF inception date.
- A separate Vanguard summary prospectus confirms that VTI is "an exchange-traded share class of Vanguard Total Stock Market Index Fund" (https://www.sec.gov/Archives/edgar/data/36405/000003640526000197/f44849d1.htm , local `vti-prospectus.htm`, SHA-256 `3d5e8470898a4a195f8682ce2b824f7f3dac73f4d98a0da30c6a53b4fe7ce841`). It states the share-class structure but no inception date.
- **Not every contender started later than the chosen fund.** Two verified cases decide by other rules (design erratum item 4; SME finding 4):
  - **IWM ties IJR on 2000-05-22.** The alphabetical tie rule selects IJR. The 2004 iShares prospectus confirms both tickers as used then (Trading Symbol: IJR for the S&P SmallCap 600 Index Fund; Trading Symbol: IWM for the Russell 2000 Index Fund) and gives both inception dates as 05/22/00. Source: iShares S&P/Russell series prospectus dated 2003-08-01, revised 2004-01-20 (https://www.sec.gov/Archives/edgar/data/1100663/000119312504006258/d497.txt , local `ishares-ijr-iwm-2004-497.txt`, retrieved 2026-12-09, SHA-256 `d9caaad2cf1c933930f09c20f082dd56d5fd384b56e241453fd400f7263fa08e`).
  - **ADRE started trading on 2002-11-13, before EEM's 2003-04-07 inception.** The breadth test excludes ADRE before the date ranking (section 7), so EEM is chosen. ADRE's initial deposit was 2002-11-08; both dates are kept in section 7.
  - Every other contender inception is later than the chosen fund of its mandate. No document shows a date or ticker that changes a winner.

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
- Coverage: every regular session from 2005-01-03 to 2027-12-31 (5,785 sessions), the exceptional closures and the **scheduled** early closes. Scheduled early closes are at 13:00 America/New_York.
- The 48 early-close entries are *scheduled* early closes: 23 Fridays after Thanksgiving, 13 Christmas Eves and 12 July 3 sessions. An intraday venue outage is not a scheduled early close and does not remove a session. For example, the NYSE systems halt at 15:56 on 2005-06-01 (Armstrong record, page 19) left that session in the calendar. An intraday outage belongs in market-event evidence if it affects a particular bar (design erratum item 6; SME finding 8).

**Two build steps (SME finding 7).** The calendar was produced and checked in two independent steps:

1. The saved generator (`downloads/prereg-evidence/build_calendar.py`, outside git) takes its session dates, exceptional closures and early closes from `exchange_calendars` 4.13.4 (XNYS), the same library and version the SME used. This includes the 2027 dates.
2. An independent reconstruction from the exchange notice gives the same dates. For 2027 the implementer removed the 10 NYSE published holidays from the 2027 weekdays and obtained the same 251 sessions as the calendar. The SME also independently reproduced the dates from the published exchange records. No exceptional closure is assumed for 2027; future emergency closures remain unknown.

Calendar sources (retrieved 2026-12-09):

| Source | URL | SHA-256 |
|---|---|---|
| exchange_calendars 4.13.4, XNYS definition (holiday rules and exceptional closures) | https://github.com/gerrymanoim/exchange_calendars | `baa39f07163abafcf2800b69edc5d920c3db0a64f8bbb30dc7d522883d0b5bd7` (file `exchange_calendar_xnys.py`) |
| NYSE holiday calendar (published holidays and early closes, 2026 to 2028) | https://www.nyse.com/trade/hours-calendars | `9cba1733336a48af41077fc80015a7990a1e83103fe8a5439315330634b7dfde` (local `nyse-hours-calendars.html`) |

The single NYSE page above covers only 3 of the 48 scheduled early closes across the calendar range 2005–2027 (2026-11-27, 2026-12-24, 2027-11-26) and none of the 5 exceptional closures. The historical exchange records below support the rest (SME finding 8). All 5 exceptional dates and 47 of the 48 scheduled early closes have support from exchange-authored records. For 2011-11-25, two contemporary publications reproduce the date and the 13:00 time; an original NYSE notice for that date could not be retrieved. That source limit is recorded below.

Scheduled early closes by year range, with the independent basis for 13:00 New York time:

| Years | Scheduled early closes | Independent basis | Local file | SHA-256 |
|---|---:|---|---|---|
| 2005–2010 | 12 | NYSE historical special-closings record lists each date and time on pages 19–20. The available copy is hosted outside NYSE. | `nyse-closings-armstrong.pdf` | `cbebd12230d3600a92922a97791d4601c6d6326e1b2b0d9348d1d6b1f22f6f77` |
| 2011 | 1 | Two publications reproduce the 2011-11-25 date and 13:00 time. The original exchange page could not be retrieved. | `nyse-2011-calendar-streetinsider.html`, `amex-holiday-schedule-investmentu.html` | `1fd4f2b56cbcaf30bfb5a0828e482bcbe781186d743309b8e44fdebedd65ae90`, `d3e6c6504a3307e70f29e09626c8b8435ae9f60f884cf04745bbc3ecf1b95afc` |
| 2012–2014 | 9 | NYSE rule filing names July 3, the Friday after Thanksgiving and December 24 for each year (page 2). | `nyse-2013-holidays-34-68243.pdf` | `f85c48fdec9f34c71500fe96b06de4dd8cbc7cb12313ee5ae59a24d2b43b2d6f` |
| 2015–2017 | 5 | NYSE Group notices identify the dates for 2015, 2016 and 2017. | `nyse-2016-holidays-notice.pdf`, `nyse-2017-holidays-notice.pdf` | `27c9870ee1525a221306ce967961fdb6a5f1ff1e2debe80aeca0053be885e357`, `aac47989d38715641d600e40475efdfc3c17859d258adcc0fd8d9ed19632b52b` |
| 2018–2021 | 9 | The two NYSE Group notices together cover all nine dates. | `nyse-2018-2020-holidays-notice.pdf`, `nyse-2019-2021-holidays-notice.pdf` | `b13c0181091b10164319992cb537e948e2d4ee8ceff71f61fdfe7989ccd89812`, `bfc91ff0fef5ecbdce022898e1ae622579c06257918a0bb9995750dc5bafb58a` |
| 2022–2027 | 12 | The two NYSE Group notices cover all twelve dates. Future dates reflect the published schedule. | `nyse-2022-2024-holidays-notice.pdf`, `nyse-2025-2027-holidays-notice.pdf` | `b8537e458aa0f7123c014056da9260d08f3e874b32f7f617d99451f36e049e90`, `6d719aaaf827c909f362725293c8e932f1b879687e4705eeb8a16f7201fe3355` |

URLs for the early-close sources:

- NYSE special closings, archival copy (pages 19–20): https://s3.amazonaws.com/armstrongeconomics-wp/2013/07/NYSE-Closings.pdf#page=19
- 2011 contemporary report of the NYSE release: https://www.streetinsider.com/Insiders%2BBlog/NYSE%2BReleases%2B2010%2Band%2B2011%2BHoliday%2BCalendar/4915576.html (archived copy via web.archive.org, capture 20161021134200; the live page returned a bot challenge)
- 2011 reproduced schedule: https://investmentu.com/amex-holiday-schedule/
- NYSE rule filing (2012–2014 early closes), page 2: https://www.sec.gov/files/rules/sro/nyse/2012/34-68243.pdf
- 2015–2016 notice: https://ir.theice.com/press/news-details/2014/NYSE-Group-2016-Holiday-Calendar-and-Early-Closings/default.aspx
- 2016–2017 notice: https://ir.theice.com/press/news-details/2016/NYSE-Group-Announces-2017-Holiday-and-Early-Closings-Calendar/default.aspx
- 2018–2020 notice: https://ir.theice.com/press/news-details/2017/NYSE-Group-Announces-2018-2019-and-2020-Holiday-and-Early-Closings-Calendar/default.aspx
- 2019–2021 notice: https://ir.theice.com/press/news-details/2018/NYSE-Group-Announces-2019-2020-and-2021-Holiday-and-Early-Closings-Calendar/default.aspx
- 2022–2024 notice: https://ir.theice.com/press/news-details/2021/NYSE-Group-Announces-2022-2023-and-2024-Holiday-and-Early-Closings-Calendar/default.aspx
- 2025–2027 notice: https://ir.theice.com/press/news-details/2024/NYSE-Group-Announces-2025-2026-and-2027-Holiday-and-Early-Closings-Calendar/default.aspx

The six NYSE Group notice files are the press-release PDFs linked from the pages above (hosted on s2.q4cdn.com); the live pages returned a bot challenge to a direct request. The implementer read each page and downloaded its PDF on 2026-12-09.

Exceptional closures in the range, with the exchange-authored source for each:

| Date | Reason | Source (local file, SHA-256) |
|---|---|---|
| 2007-01-02 | NYSE closed for the funeral of President Gerald Ford | SEC press release 2006-222 (`ford-sec-press-release.html`, `44e5446000bcdf1aa5a5373c327e86b9ea415063a63eb45f70aeff9c522ee6ed`); NYSE special-closings record page 19 (`nyse-closings-armstrong.pdf`) |
| 2012-10-29 | NYSE closed for Hurricane Sandy | NYSE filing 34-68137 (`sandy-nyse-filing-34-68137.pdf`, `e2ab90da7404509e521c89822394e9e5238f4414ca12d523ab0fd8ef35cd7e8b`); SEC Regulation SHO FAQ (`sandy-sec-faq.html`, `0a9430166e317fb0627783d9efab7ef5b6a80cc5869035b68ba80b234fe50e96`) |
| 2012-10-30 | NYSE closed for Hurricane Sandy | Same NYSE filing 34-68137 and SEC FAQ |
| 2018-12-05 | NYSE closed for the funeral of President George H. W. Bush | NYSE Group notice (`bush-nyse-notice.pdf`, `46e28f7864ed20dac04b3acfc51a4cbea6937f57ba01d427226e6837c8785b7c`) |
| 2025-01-09 | NYSE closed for the funeral of President Jimmy Carter | NYSE Group notice (`carter-nyse-notice.pdf`, `b83882b2f29554a969c30f5a48c37eff3b6baab449273bfdb3d8c3df62244c69`) |

URLs for the exceptional-closure sources:

- Ford: https://www.sec.gov/newsroom/press-releases/2006-222-sec-supports-decision-securities-markets-observe-national-day-mourning-former-president-gerald-r
- Sandy (NYSE filing, pages 2–3): https://www.sec.gov/files/rules/sro/nyse/2012/34-68137.pdf
- Sandy (SEC FAQ): https://www.sec.gov/files/divisions/marketreg/regulation-sho-faq-regarding-hurricane-sandy.htm
- Bush: https://ir.theice.com/press/news-details/2018/New-York-Stock-Exchange-to-Honor-President-George-H-W-Bush/default.aspx
- Carter: https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/default.aspx

The Bush and Carter files are the press-release PDFs linked from the pages above. Together these exchange-authored records support all five exceptional closures independently of the library.

Verification (throwaway script outside git, `downloads/prereg-evidence/verify_calendar.py`, reads the committed file):

- The session count of each year from 2005 to 2025 equals the T24 counts: 252, 251, 251, 253, 252, 252, 252, 250, 252, 252, 252, 252, 251, 251, 252, 253, 252, 251, 250, 252, 250. All 21 match.
- The frozen range 2005-01-03 to 2026-12-04 has 5,516 sessions (design A.2).
- The 15 training starts and the 15 test starts of A.6, computed from the calendar, equal the registration values. The last test end is 2026-02-20.
- The partial tail 2026-02-23 to 2026-12-04 has 199 sessions (design A.6).
- The T24 test itself comes with build step 1.

## 12. Data source (B.5, owner decision)

- Source: EODHD. Plan: "EOD Historical Data: All World".
- Terms: accepted by the owner at account creation (2026-12-08). The registration needs no vendor reply, no risk-acceptance text and no guard condition for vendor rights.
- The owner buys one paid month when the implementer reaches the download step (A.11 step 5). No price-history series was downloaded for this registration. Some archived issuer pages and factsheets carry incidental price or return figures; none was used for fund selection and none is recorded in this file (SME finding 7).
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
- No price-history series was downloaded. Incidental price or return figures in the archived issuer pages and factsheets played no part in selection. No backtest ran. No strategy or fund performance result was read (SME finding 7).