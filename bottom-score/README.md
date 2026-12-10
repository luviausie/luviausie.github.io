# Bottom Formation Score

Live page: https://luviausie.github.io/bottom-score/

Scores Bitcoin, gold, silver and crude oil out of 100 on seven signal groups
(valuation 25, momentum 20, sentiment 15, cycle 15, capitulation 10, demand 10,
reversal 5). A GitHub Actions job (`.github/workflows/bottom-score.yml`) runs
every day at 22:17 UTC (05:17 WIB), rescores everything and commits
`data/latest.json` and `data/history.json`, which the page reads.

## Where the numbers come from

| Kind | What | Source |
| --- | --- | --- |
| AUTO | BTC price, MVRV, MVRV Z-score, realized price, RSI, 200-week MA, cycle timing | Coin Metrics community API, Coinbase spot |
| AUTO | Crypto Fear & Greed | alternative.me |
| AUTO | BTC perp funding (24h average) | Hyperliquid |
| AUTO | Gold, silver, WTI, Brent, DXY prices, RSI, moving averages, drawdowns | Yahoo Finance (front-month futures) |
| AUTO | Managed-money positioning for gold, silver, WTI | CFTC Disaggregated COT (weekly) |
| HYBRID | Live price vs a level you keep (BTC holder cost bases, gold support, shale breakeven, Brent consensus) | `config/manual.yaml` → `inputs` |
| MANUAL | ETF flows, central-bank buying, Fed stance, OPEC+, IEA balance, silver deficit and similar | `config/manual.yaml` → `items` |

## Updating the manual inputs

Edit `config/manual.yaml` on GitHub (pencil icon). Each item has
`status: yes | partial | no`, a one-line `reading`, a `source` and an `as_of`
date. Committing the file triggers a rescore within a minute or two. The page
marks manual items older than 45 days as stale.

## Running it yourself

```
pip install requests pyyaml
python bottom-score/scripts/score.py
```

The workflow can also be started by hand from the Actions tab
("Bottom Formation Score" → Run workflow).
