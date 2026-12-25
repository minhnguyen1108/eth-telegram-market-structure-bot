# ETH/USDT Market Structure Bot

This project scans `ETH/USDT` using a market structure + price action approach, sends alerts to Telegram, stores trade history in a database, and tracks win rate automatically.

## Strategy

The bot uses two timeframes:

- `4h`: determines the higher-timeframe bias using market structure and EMA50.
- `15m`: looks for break of structure, pullback into value, and price action confirmation.

The bot can also scan a larger swing setup layer:

- `1d`: determines the swing bias.
- `4h`: looks for swing entries using the same structure and pullback logic.

A valid setup requires:

1. Higher-timeframe bias is aligned.
2. A break of structure appears on `15m`.
3. Price pulls back into the `0.382` to `0.618` zone of the latest impulse.
4. A confirmation candle appears as an `engulfing` candle or `pin bar`.
5. The internal setup score is above the configured threshold.

## XAU London Breakout-Retest (paper mode)

Enabled with `XAU_SESSION_ENABLED=true` (GitHub repository variable). This section describes the paper record:
signals are stored and sent to Telegram. Real orders: see "XAU live trading on Bitget" below.

- Data: Bitget `XAUUSDT` USDT-M perpetual, 15m candles (public endpoint, no API key).
- Asian range: high/low of candles opened 00:00-07:00 UTC.
- Signal: the first 15m candle opened 07:00-10:00 UTC that closes outside the range.
- Entry: limit at the broken edge, valid for 6 candles; cancelled if price does not retest.
- SL: 0.6 x daily ATR14 from the entry. TP: `XAU_SESSION_RR` x Asian range height (default 1.0), so the real
  reward/risk varies per trade. Without daily history the paper SL falls back to the opposite range edge and no live
  order is placed.
- Forced exit: 20:00 UTC of the day after the signal. A Friday trade is closed at 20:00 UTC the same day, so nothing is
  held over the weekend. Yesterday's and today's trades can therefore be open together for part of a day.
- Fee guard: no setup when the target is smaller than two round-trip fees (0.16% of the price, about $5.8 at $3,640).
  On 25/12/2026 the market was closed for Christmas and the Asian range was only $2.65 against $2.91 of fees, so even a
  trade that hit its target would have lost money. In the backtest the guard skips 3 days, all in 2023.
- One setup per UTC day, none on Saturday/Sunday. `pnl_r` is stored net of Bitget fees (maker in, taker out).
- Trade lifecycle: `PENDING` -> `OPEN` -> `CLOSED`, or `PENDING` -> `CANCELLED`. Only `CLOSED` trades count in winrate.
- Daily summary: XAU paper trades get their own Telegram report and are excluded from the stored `daily_summaries`.

Backtest reference (current exit, ATR filter on, Bitget fees, 1 oz per trade = the live size):

| Data | Stop | Trades | Winrate | Total | Max drawdown | Worst trade |
|---|---|---|---|---|---|---|
| PAXG 9/2020-10/2023, not used to pick the stop | opposite edge (old) | 209 | 56% | -$58 | $155 | -$57 |
| PAXG 9/2020-10/2023, not used to pick the stop | **0.6 x ATR (current)** | 209 | 67% | +$170 | $178 | -$31 |
| PAXG 9/2020-10/2023, not used to pick the stop | closer of the two | 209 | 55% | -$68 | $201 | -$28 |
| PAXG 11/2023-11/2026 | opposite edge (old) | 212 | 60% | +$1,230 | $334 | -$290 |
| PAXG 11/2023-11/2026 | **0.6 x ATR (current)** | 212 | 66% | +$1,592 | $275 | -$180 |
| PAXG 11/2023-11/2026 | closer of the two | 212 | 60% | +$1,500 | $251 | -$99 |
| Bitget 12/2025-12/2026 | opposite edge (old) | 86 | 66% | +$1,237 | $360 | -$308 |
| Bitget 12/2025-12/2026 | **0.6 x ATR (current)** | 86 | 69% | +$1,665 | $197 | -$104 |
| Bitget 12/2025-12/2026 | closer of the two | 86 | 66% | +$1,533 | $238 | -$101 |

Do not tighten the stop to cut the loss per trade, change the size instead: over the 421 PAXG trades 0.6 x ATR beat the
tighter "closer of the two" (paired t = 2.4, in ATR units), also on the years not used to pick it. The edge is thin
after Bitget fees (+0.10R per trade over the 421 trades); fees take about a third of the gross profit. Dollar results
grow with volatility: ATR14 averaged about $59 on these trades and was about $100 in 12/2026.

Until 25/12/2026 every trade was closed at 20:00 UTC of the signal day. Holding one more day took the 421 PAXG trades
from +$1,038 to +$1,762 and lowered the drawdown in both PAXG periods, but raised it from $123 to $197 on the Bitget
year. The evidence is weak (paired t = 2.1): the exit was picked from about 20 variants on all six years, so no period
is an independent test of it, and most of the gain comes from 2022 and 2026.

- ATR tag: each setup stores the daily ATR14 as % of price (weekday bars before the signal day). Setups with
  `atr_pct >= XAU_SESSION_MIN_ATR_PCT` (default 1.4) are tagged "ĐẠT", the others "BIẾN ĐỘNG THẤP" (tracked
  only). All setups are still recorded; the daily report splits the two groups. On 2024-2025, where the threshold was
  picked, the filter turns -0.08R into +0.10R per trade; on 9/2020-10/2023 it did not help (+0.07R without it, +0.06R
  with it).
- A setup found after its limit order expired (late scan) is not announced.

## XAU D1 Trend (paper mode)

Enabled with `XAU_TREND_ENABLED=true`. Meant to offset the London setup: it earns in sustained trends, when
intraday breakouts fail. Same Bitget feed (4H candles aggregated into UTC weekday daily bars).

- Entry: daily close above the high of the previous `XAU_TREND_LOOKBACK` bars (20). LONG only, breakdowns are ignored.
- Initial stop: `XAU_TREND_ATR_MULT` x ATR14 (2.0). The stop trails each close and only moves in the trade's favour.
- No take profit, one position at a time, `pnl_r` net of taker fees on both sides. Telegram on entry, stop moves, exit.
- Trailing state lives in `setup_json` (`stop_loss`, `last_day`), no schema change.

Backtest reference (20 bars, 2x ATR, taker fees, no overnight swap / funding):

| Data | Side | Trades | Winrate | Per trade | Total |
|---|---|---|---|---|---|
| Gold futures 2000-2026 | **LONG (current)** | 163 | 45% | +0.41R | +66.9R |
| Gold futures 2000-2026 | SHORT (dropped) | 129 | 29% | -0.28R | -36.4R |
| PAXG 9/2020-11/2026 | **LONG (current)** | 28 | 57% | +0.84R | +23.6R |

The PAXG years include a strong bull market (2020-2023 made only +1.0R), so expect less than +0.84R per trade. Without
shorts nothing offsets a long decline: in 9/2011-12/2015 shorts made +4R while longs lost about 1R.

## XAU live trading on Bitget

When the three `BITGET_API_*` secrets are set, every new XAU paper signal is mirrored with real Bitget USDT-M
orders. There is no separate on/off variable: removing the secrets is the off switch. The paper record keeps
its own R results; live state is stored per signal in `bitget_order_status` and `bitget_live_json`.

Requirements, checked before every entry (otherwise the signal is marked `LIVE_SKIPPED` and nothing is sent):
- Futures account in **hedge mode** (both legs trade XAUUSDT and must not net out).
- Leverage set on Bitget so that `stop distance % x leverage < 50%` (e.g. 5x for the D1 stop of ~6%).
- Secrets `BITGET_API_KEY`, `BITGET_API_SECRET`, `BITGET_API_PASSPHRASE` (trade permission only, no withdrawal).
  Keep `BITGET_TRADING_ENABLED=false` unless the old ETH strategy should trade live too.

Behaviour:
- Fixed size 0.01 lot = 1 oz per order on both legs (`LIVE_ORDER_LOTS` in `src/xau_live.py`). The initial D1 stop is
  2 x ATR and the London stop 0.6 x ATR, so one D1 loss at the initial stop costs about as much as three London losses.
- London: only days that pass the ATR filter. GTC limit at the broken edge; after a (partial) fill the rest is
  cancelled and a size-bound SL (`loss_plan`) and TP (`profit_plan`) are placed; unfilled orders are cancelled at
  expiry; open legs are closed at market at 20:00 UTC of the next day (Friday legs the same day).
- Up to three legs can be open at once: yesterday's and today's London trade plus the D1 trend. Keep isolated margin
  free for 3 oz, otherwise Bitget rejects the newest order.
- D1 trend: market entry (skipped if more than 24 h after the daily close) with a size-bound SL placed in the same
  run; the exchange SL follows the paper trailing stop; the leg is closed when the paper trade exits.
- Both scan and evaluate runs sync live legs, so a fresh London fill is unprotected for at most ~8 minutes.
- Without the secrets nothing is synced either: close open live legs on Bitget before removing them.
- If SL/TP cannot be placed the leg is closed at market (`LIVE_FAILED`) and Telegram alerts.

## Automated Jobs

The bot uses three jobs:

1. Signal scan every 15 minutes.
   The bot sends a Telegram message only when a valid signal is found.
   It can scan both intraday and swing setups in the same execution.
2. Trade evaluation on a 15-minute cycle offset from the scan.
   This checks whether open trades hit `TP` or `SL`, updates rolling win rate separately for intraday and swing trades, and stores improvement recommendations when performance is weak.
3. Daily summary at `00:05` Asia/Bangkok time.
   This summarizes the previous trading day.

## Commands

Install dependencies:

```bash
pip install -r requirements.txt
```

Run signal scan:

```bash
python -m src.main scan
```

Run trade evaluation:

```bash
python -m src.main evaluate
```

Run daily summary:

```bash
python -m src.main daily-summary
```

## Deployment

As of June 25, 2026, the live setup is:

- GitHub Actions for execution
- External scheduler (`cron-job.org`) for reliable triggering
- Firebase Cloud Firestore for storage

Why this setup:

- Some new repositories do not trigger GitHub `schedule` reliably enough for a time-sensitive bot.
- External schedulers are more predictable for fixed execution times.
- GitHub Actions still provides a simple and free execution layer for public repositories.
- Firestore avoids Neon free-plan compute-hour limits for this lightweight scheduled bot.
- The bot uses Binance public market data through `data-api.binance.vision`, which is more suitable for public market-data access from U.S.-hosted runners.

## Storage Backend

The bot supports two storage backends:

- `DATABASE_BACKEND=firestore`: recommended for the live free setup.
- `DATABASE_BACKEND=sql`: fallback mode for SQLite/Postgres using `DATABASE_URL`.

Firestore collections used by the bot:

- `trade_signals`
- `strategy_insights`
- `daily_summaries`
- `app_metadata`

Set `FIRESTORE_COLLECTION_PREFIX` only if you want isolated collection names, such as `prod_trade_signals`.

## Environment Variables

Required secrets:

- `FIREBASE_PROJECT_ID`
- `FIREBASE_SERVICE_ACCOUNT_JSON`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

Optional settings:

- `DATABASE_URL`
- `FIRESTORE_COLLECTION_PREFIX`
- `SYMBOL`
- `TIMEFRAME`
- `HIGHER_TIMEFRAME`
- `RISK_REWARD`
- `MIN_SIGNAL_SCORE`
- `SWING_ENABLED`
- `SWING_TIMEFRAME`
- `SWING_HIGHER_TIMEFRAME`
- `SWING_RISK_REWARD`
- `SWING_MIN_SIGNAL_SCORE`
- `MAX_OPEN_TRADES_PER_TIMEFRAME`
- `WINRATE_ALERT_THRESHOLD`
- `TIMEZONE`
- `SEND_SCAN_STATUS_WHEN_NO_SIGNAL`

## Firebase Setup

1. Create a Firebase project and enable Cloud Firestore in Native mode.
2. Create a service account key from Google Cloud IAM or Firebase project settings.
3. Save the full JSON key as the GitHub secret `FIREBASE_SERVICE_ACCOUNT_JSON`.
4. Save the Firebase project ID as the GitHub secret `FIREBASE_PROJECT_ID`.
5. Keep the workflow env value `DATABASE_BACKEND=firestore`.

## Scheduler Notes

GitHub workflow files are configured for `workflow_dispatch` only.

The external scheduler is responsible for calling:

- `Scan Signals`
- `Evaluate Trades`
- `Daily Summary`

This avoids duplicate runs and makes the execution schedule easier to control.
