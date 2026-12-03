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

The evidence points the same way as the paper, but only part of it is
statistically significant.

| Test | Estimate | t-statistic | Significant at 5%? |
|---|---|---|---|
| Student's t-test on the High−Low quintile return (primary test) | 0.92% per month, 137 months | 1.50 (p = 0.137) | No |
| Four-factor alpha of the same portfolio | 1.20% per month | 1.99 | Borderline |
| Fama-MacBeth coefficient on last month's customer return | 0.091 | 2.16 | Yes |
| Pooled regression, month fixed effects, clustered by month | 0.091 | 3.18 | Yes |

- A supplier's return is positively and significantly predicted by its
  customers' return the month before (the two regression tests).
- The long-short portfolio, which is the paper's headline test, earns a positive
  0.92% a month but cannot be distinguished from zero in this sample.
- The primary test was fixed before the data was examined. Some alternative
  specifications do clear t = 2, but choosing among them after the fact would
  not be a test, so they are reported in the script output as context only.

## Limitations

These come from using free data and are the main reason the result is weaker
than a CRSP-based replication would be.

- **Survivors only.** Yahoo Finance carries only firms that are still listed.
  200 of the 552 suppliers could be matched, and customers that were later
  acquired (Whole Foods, the old Raytheon) are missing.
- **Equal-weighted only.** There are no free historical share counts, so the
  paper's value-weighted portfolios cannot be built.
- **Small cross-section.** About 21 suppliers a month, against several hundred
  in the paper.
- **Scraped links.** Customer names come from a regular-expression pass over
  10-K text, not the Compustat segment files, and were matched to tickers by
  hand. About half of the 2,260 links name a listed customer.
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

## Reference

Cohen, L. and Frazzini, A. (2008). Economic Links and Predictable Returns.
*Journal of Finance*, 63(4), 1977–2011.
