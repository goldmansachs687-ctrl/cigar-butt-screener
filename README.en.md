# Cigar Butt Screener

[简体中文](README.md) · **English**

A Python toolkit for researching U.S. small-cap stocks that may trade below the realizable value of their assets. The idea behind “cigar butt” investing is to look for a large enough discount that common shareholders could still recover more than the current market value of their shares after costs and senior claims.

The screener matches share prices on a chosen valuation date with SEC filings available at the relevant cutoff. It helps researchers trace each candidate back to the original filings, pricing assumptions, and valuation worksheets, then test how the discount holds up under weaker recoveries, disposal costs, and operating cash burn.

## What it screens for

| Signal | What to check |
| --- | --- |
| Net current asset value (NCAV) | Does common equity market capitalization come in at or below two-thirds of current assets after subtracting all liabilities and other senior claims? |
| Net cash coverage | How much cash could remain for common shareholders after debt, restrictions on cash, and operating cash burn? |
| Stakes in listed companies | What are the holdings worth at the quoted prices for each share class? What remains after pledges, taxes, and parent-company obligations? |
| Asset sales and liquidations | What do the filings say about the transaction status, proceeds, creditor priority, and potential distributions to common shareholders? |

The four signals are evaluated independently. The screen prioritizes candidates for review. Conclusions depend on checking the underlying filings and stress-testing the valuation.

## Start with a worked example

The December 1, 2026 review covered 66 companies. None made the final shortlist, 19 were placed on the watchlist, and 47 were excluded. For each company, the report records what might explain the discount, the main risk, and what evidence would change the conclusion. The narrative reports are in Chinese and link to the original SEC filings.

- [Final review and company-level conclusions](scans/2026-12-01-full/final_shortlist.md)
- [Filings and valuation work for the 46 companies added to the review](scans/2026-12-01-full/expanded_deep_review.md) · [Financial reconciliation table](scans/2026-12-01-full/expanded_review_metrics.csv)
- [Initial due diligence on five companies](scans/2026-12-01-full/deep_dive_memo.md) · [Review of the other 15 initial candidates](scans/2026-12-01-full/remaining_15_deep_dive.md) · [Daily screening report](scans/2026-12-01-full/daily_candidates.md)

## Reproduce the results locally

Use Python 3.9 or later. The scripts use only the standard library. From the repository root, run these commands to recalculate the valuations, regenerate the final review, and run the test suite offline.

```sh
python3 -B scripts/screen.py scans/2026-12-01-full/expanded_asset_worksheets.json
python3 -B scripts/screen.py scans/2026-12-01-full/full_review_worksheets.json
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
python3 -B -m unittest discover -s tests -v
```

For a new market-wide scan, choose a completed U.S. trading session and run `python3 -B scripts/daily_scan.py --as-of YYYY-MM-DD --live` with the session date. Live SEC requests require your real name and contact email in the `SEC_USER_AGENT` environment variable, and the scan requires access to market data. Rebuilding the full stock universe offline requires local SEC bulk snapshots and a market data cache. [Scanner, universe construction, and comparisons across dates (Chinese)](scripts/README-v4.md)

## Contributing

Bug reports, suggestions, and pull requests are welcome. [Contributing guide](CONTRIBUTING.md#english)

## License

The project code and original documentation are available under the [MIT License](LICENSE). Third-party market data and filings are subject to any applicable terms of their sources.
