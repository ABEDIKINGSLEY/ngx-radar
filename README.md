# NGX Radar by Abedi Kingsley

Records every NGX stock's closing price each trading day, works out trends, 52-week ranges, RSI and
moving averages, sends a private Telegram summary after the close, and publishes an educational screener at
**https://abedikingsley.github.io/ngx-radar/**.

Education and research only. Not investment advice.

## What runs when (Lagos time)
| When | What |
|---|---|
| 17:15 Mon–Fri | Records today's prices, analyses every stock, updates the dashboard, sends Telegram |
| 19:00 Mon–Fri | Backup run (does nothing if 17:15 already worked; skips public holidays) |
| 09:00 Saturday | Rule tests (backtest) on the stored history, after fees |

## Deep analysis of any stock
Send your NGX Radar Telegram bot `/analyse ZENITHBANK` (or several: `/analyse mtnn, gtco`, or just a company name).
Within about 15 minutes (07:00–22:45) you get a chart and a full report:
- **Technical:** NGX's 52-week range, 1-week to 1-year returns, trend, 20/50/200-day averages, RSI, MACD, volatility,
  biggest fall from a peak, strength vs the All-Share Index, volume trend, support/resistance, liquidity, score /10
- **Fundamental:** read from the company's latest results PDF in its NGX filings (free) by Gemini, then cross-checked
  (figures must appear in the PDF text, EPS must match profit ÷ shares, the filing must belong to the company).
  Revenue and profit growth vs inflation, margin, P/E, P/B, ROE, EPS, debt/equity, current ratio, cash quality,
  dividend yield, score /10. Banks and insurers get a capital test instead of debt tests.
  On a paid NGN Market plan (Hobby and above) the company profile is used automatically.
- **What the numbers say:** a plain-English summary of how the two pictures fit together.
You can also run **Actions → NGX Radar requests → Run workflow** and type the symbols.

## Full reports on the website
Every night after the close, the dashboard gets the full technical report for every stock (returns, strength vs the
ASI, volatility, support/resistance, chart checklist). Fundamentals are added on a rotation: filings for 25 stocks are
checked each night and up to 12 new results PDFs are read, so all stocks are covered within about a week and new
quarterly results show up within about a week of being filed. Search or click any stock to see it.
The public page shows checklists ("7 of 9 checks"), not ratings; scores out of 10 appear only in your private Telegram.

**Which stocks go first each night:** companies that have just filed results (from one market-wide filings check),
then your watchlist, then the most-traded stocks not yet covered, then whoever was checked longest ago.

## How the fundamentals are checked
Every figure read from a results PDF must pass these before it is used:
- the filing and the company name in it must match the stock
- assets = equity + liabilities (within 2%); profit before vs after tax must make sense
- the unit (₦, ₦'000, ₦m) must give a believable price-to-book and price-to-sales
- numbers in brackets must be negative; key figures must appear in the PDF text, with the page and printed line kept as evidence
- EPS must roughly equal profit ÷ shares (otherwise flagged: bonus/rights issues change the share count)
Status shown: ✅ verified · 🟡 partly verified (e.g. scanned PDF, or one figure not found in the text) · ⚠️ unverified (not used) ·
❌ rejected (not used, reason given). Profit used is profit attributable to owners of the parent; FX gains and one-offs are
separated out, and flagged when they are over 30% of profit before tax. Banks get cost-to-income, loan-to-deposit,
net interest income growth, NPL (vs the CBN's 5% limit) and capital adequacy instead of debt and current-ratio tests.
Results older than 5 months are flagged.

**Safety:** if tonight's build looks wrong (too few stocks, invalid numbers), the website keeps yesterday's version and
Telegram tells you. Failed PDF reads retry after 1, 2 and 4 days, then go on a "needs manual review" list sent on Fridays.
Every PDF is logged in `data/ledger.json` (stock, period, file fingerprint, status).

## Secrets (Settings → Secrets and variables → Actions)
| Name | What |
|---|---|
| `NGN_API_KEY` | Your NGN Market API key (same as Markets Made Simple) |
| `TELEGRAM_BOT_TOKEN` | A NEW Telegram bot just for NGX Radar (from @BotFather). Don't reuse the news desk or Markets Made Simple bot: two bots reading the same messages steal each other's taps |
| `GEMINI_API_KEY` | A free Gemini key, ideally from a NEW Google project so it has its own daily allowance (aistudio.google.com) |
| `TELEGRAM_CHAT_ID` | Your Telegram chat ID |
| `WATCHLIST_JSON` | Optional, private. Your holdings and stocks to watch (example below) |

Watchlist example (one line):
```
{"holdings":[{"symbol":"ZENITHBANK","entry":45.5,"units":2000,"stop":40,"target":60}],"watch":["MTNN","DANGCEM","GTCO"]}
```
It is kept in a secret, so your holdings never appear on the public dashboard or in the repository.

## Manual runs (Actions → NGX Radar → Run workflow)
- `check`: tests the connections and the history endpoint
- `seed`: once, loads past prices if your NGN Market plan allows it
- `daily`: record and analyse now
- `report`: analyse and send Telegram again without recording
- `backtest`: run the rule tests now

## Settings (top of radar.py)
`COMMISSION` (your broker's rate, default 1.35%), `LIQUIDITY_MIN_VALUE` (default ₦5m a day),
`NEAR_LOW_PCT`, `RSI_LOW` / `RSI_HIGH`, `ALERT_COOLDOWN_DAYS`. In analyse.py: `INFLATION_PCT` (update monthly from the NBS).

## Files
- `data/prices.csv`: the price history the bot builds (don't delete it)
- `docs/`: the dashboard (GitHub Pages must publish from **main** and **/docs**)
