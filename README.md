# Customer momentum, out of sample

An out-of-sample test of Cohen and Frazzini (2008), *Economic Links and
Predictable Returns* (Journal of Finance), on a customer–supplier dataset built
from scratch out of SEC 10-K filings.

**The paper's claim.** When a firm's major customers have a good month in the
stock market, the firm's own stock tends to rise the *following* month, because
investors are slow to connect the two. In 1980–2004 data, buying suppliers whose
customers just did well and shorting those whose customers did badly earned
about 1.55% a month.

**What this project does.** It rebuilds the customer–supplier links for
2005–2025, a period after the paper's sample ends, and tests whether the effect
is still there.

## Result

The evidence points the same way as the paper, but how strong it looks depends
on the test and on how the standard errors are computed.

The paper's 1.55% a month is an *abnormal* return: what is left after adjusting
for standard risk factors. The like-for-like number here is therefore the
factor-adjusted alpha, not the raw return.

| Test | Estimate | t, classical | t, Newey-West |
|---|---|---|---|
| High−Low quintile portfolio, raw return | 0.91% per month | 1.49 (p = 0.139) | 1.80 |
| High−Low, four-factor alpha (compare with the paper's 1.55%) | 1.19% per month | 1.89 | 2.51 |
| Fama-MacBeth coefficient on last month's customer return | 0.092 | 2.19 | 2.20 |
| Pooled regression, month fixed effects | 0.091 | 3.18 (clustered by month) | n/a |

137 months, August 2013 to February 2026, equal-weighted. Newey-West standard
errors (4 lags) allow for returns being correlated across months.

- **Portfolio test.** The abnormal return is 1.19% a month against the paper's
  1.55%. It is not significant with classical standard errors (t = 1.89) and is
  significant with Newey-West errors (t = 2.51). The raw return is not
  significant either way. A result that changes with the choice of standard
  error should be read as suggestive, not settled.
- **Regression tests.** A supplier's return is positively and significantly
  predicted by its customers' return the month before, under both kinds of
  standard error.
- **Holdout months.** The portfolio specification (quintiles, $5 price floor, at
  least 15 suppliers a month) was chosen while working with links from 2005–2019
  filings. The git history does not record that, so it cannot be shown to be
  pre-registered. The 69 months from April 2020 on were added afterwards and are
  the only part not seen when the specification was chosen: there the raw
  High−Low is 1.35% a month (t = 1.61), against 0.46% (t = 0.52) before.
- **Other specifications.** Terciles, a longer sample and dropping the price
  floor are printed by the script. Some clear t = 2; they are context, not
  additional tests.

## Checks on the data

- **Customer matching.** Every supplier–customer pair used in the test (177
  pairs, 498 link rows) was checked by reading the filing sentence it came from.
  173 pairs were correct. Two were matched to the wrong company (1.1% of pairs,
  0.4% of rows) and two named the end customer of a contract manufacturer and
  not the actual buyer (1.1% of pairs, 1.2% of rows). All four were removed
  before the results above were produced. The audit is in
  `data/results/customer_match_audit.csv`, and the sentences are in
  `data/results/links_used.csv`. Generic names (Target, Apple, Southern) were
  all the intended company.
- **Security type.** A customer match is refused unless the security is an
  ordinary share or an ADR, so a fund or ETF sharing a ticker cannot be used.
  None were refused in this run.
- **Data-error cut.** Yahoo occasionally reports a price in the wrong units,
  which appears as a monthly return of thousands of percent. Returns above
  +500% are dropped: 13 of 82,380. None of them falls in the tested sample, so
  the result is identical with a +200% cut and with no cut at all.

## Limitations

These come from using free data and are the main reason the result is weaker
than a CRSP-based replication would be.

- **Survivors only.** Yahoo Finance carries only firms that are still listed.
  200 of the 552 suppliers could be matched, and customers that were later
  acquired (Whole Foods, the old Raytheon) are missing.
- **Equal-weighted only.** There are no free historical share counts, so the
  paper's value-weighted portfolios cannot be built.
- **Small cross-section.** 96 suppliers in total and about 21 a month, against several hundred
  in the paper.
- **Scraped links.** Customer names come from a regular-expression pass over
  10-K text, not the Compustat segment files, and were matched to tickers by
  hand. About half of the 2,260 links name a listed customer, and 490 have
  both sides matched to a firm with price data.
- **Foreign customers** enter with local-currency returns.

`verify.py` also contains a CRSP route (delisting returns, market caps,
value-weighted portfolios) for anyone with WRDS access. It has not been run.

## How it works

1. **`main.py` builds the links.** It searches EDGAR full-text search for 10-K
   filings with major-customer language, downloads them (rate-limited to stay
   under the SEC's 10 requests a second), and extracts sentences such as
   "Walmart accounted for 20% of net sales". Filters remove segments, products
   and geographic regions that use the same wording. Output: `data/links.csv`.
2. **`verify.py` runs the test.** Each month it sorts suppliers into quintiles
   on their customers' return that month, holds them the next month, and
   compares the top and bottom groups. It reports a t-test, factor alphas
   (Fama-French three factors plus momentum) and cross-sectional regressions.

## Reproduce

```
pip install -r requirements.txt
python verify.py fetch-yahoo     # download prices (a few minutes)
python verify.py                 # run the tests
```

`data/links.csv` is included, so the scrape does not need to be rerun. To
rebuild it, set a contact string for the SEC and run the scraper:

```
$env:SEC_USER_AGENT = "Your Name you@example.com"    # PowerShell
python main.py
```

## Files

| Path | Contents |
|---|---|
| `main.py` | 10-K scraper and customer-name extraction |
| `verify.py` | Ticker matching, portfolio construction, statistical tests |
| `data/links.csv` | 2,260 supplier–customer links from filings dated 2005–2025 |
| `data/results/portfolio_returns.csv` | Monthly quintile and High−Low returns |
| `data/results/panel.csv` | Supplier-month panel behind the regressions |
| `data/results/customer_matches.csv` | Which listed firm each customer name was matched to |
| `data/results/links_used.csv` | The link rows used in the test, with the filing sentence |
| `data/results/customer_match_audit.csv` | Verdict on each supplier–customer pair |

## Reference

Cohen, L. and Frazzini, A. (2008). Economic Links and Predictable Returns.
*Journal of Finance*, 63(4), 1977–2011.
