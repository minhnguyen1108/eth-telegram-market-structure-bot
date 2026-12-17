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

Enabled with `XAU_SESSION_ENABLED=true` (GitHub repository variable). Paper only: signals are stored and
sent to Telegram, no order is ever sent to Bitget.

- Data: Bitget `XAUUSDT` USDT-M perpetual, 15m candles (public endpoint, no API key).
- Asian range: high/low of candles opened 00:00-07:00 UTC.
- Signal: the first 15m candle opened 07:00-10:00 UTC that closes outside the range.
- Entry: limit at the broken edge, valid for 6 candles; cancelled if price does not retest.
- SL: opposite edge of the range. TP: `XAU_SESSION_RR` x risk (default 1.0). Forced exit at 20:00 UTC.
- One setup per UTC day, none on Saturday/Sunday. `pnl_r` is stored net of Bitget fees (maker in, taker out).
- Trade lifecycle: `PENDING` -> `OPEN` -> `CLOSED`, or `PENDING` -> `CANCELLED`. Only `CLOSED` trades count in winrate.
- Daily summary: XAU paper trades get their own Telegram report and are excluded from the stored `daily_summaries`.

Backtest reference (12/2025-12/2026, rr 1.0): 85 trades, winrate ~65%, +0.2R per trade after fees.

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
