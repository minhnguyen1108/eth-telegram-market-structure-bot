"""XAU London breakout-retest setup (paper mode).

Rules (all times UTC, 15m candles):
1. Asian range = high/low of candles opened 00:00-07:00.
2. The first candle opened 07:00-10:00 that CLOSES outside the range arms a limit order at the broken edge.
3. The limit order is valid for 6 candles after the signal candle; unfilled -> cancelled.
4. TP = entry +/- rr * range height. SL = 0.6 x daily ATR14 from the entry (`with_atr_stop`); the opposite range
   edge is only the fallback when the daily history is missing. Any open trade is closed at 20:00 of the next day;
   a Friday trade is closed at 20:00 the same day, so nothing is held over the weekend.
5. At most one setup per UTC day; no setups on Saturday/Sunday. Two trades can overlap for part of a day.
6. No setup when the target is smaller than two round-trip fees (quiet holidays such as 25/12/2026).

Backtest with this stop and exit, ATR filter on, Bitget fees: XAUUSDT 12/2025-12/2026 86 trades, WR 69%, +0.28R/trade;
PAXG 11/2023-11/2026 212 trades, WR 66%, +0.15R/trade; PAXG 9/2020-10/2023 209 trades, WR 67%, +0.06R/trade.
The exit was picked on all of these years, so none of them is an independent test of it.
Every function here is pure so the live bot and the backtest share exactly the same rules.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta

from src.binance_client import Candle

CANDLE_INTERVAL = timedelta(minutes=15)
FRIDAY = 4  # datetime.weekday()
STRATEGY_VERSION = "xau_london_bo"
TIMEFRAME = "15m"


@dataclass(frozen=True)
class XauSessionParams:
    rr: float = 1.0                  # take profit distance in Asian-range heights
    stop_atr_mult: float = 0.6       # stop distance in daily ATR14 (0.5-0.8 all backtest alike)
    range_start_hour: int = 0
    range_end_hour: int = 7
    window_end_hour: int = 10
    fill_candles: int = 6
    exit_hour: int = 20
    extra_hold_days: int = 1         # days an open trade may run past its signal day, never past Friday
    min_range_coverage: float = 0.9  # skip the day if too many Asian-session candles are missing
    maker_fee: float = 0.0002        # Bitget USDT-M limit entry
    taker_fee: float = 0.0006        # Bitget USDT-M market/stop exit
    min_target_fees: float = 2.0     # skip the day when the target is below this many round-trip fees


@dataclass(frozen=True)
class XauSetup:
    side: str
    entry_price: float
    stop_loss: float
    take_profit: float
    range_high: float
    range_low: float
    signal_close_time: datetime  # UTC, close of the breakout candle
    expires_at: datetime         # UTC, limit order no longer valid after this
    exit_at: datetime            # UTC, forced exit time
    atr_pct: float | None = None  # daily ATR14 as % of price before the signal day (volatility tag)

    def to_json(self) -> str:
        payload = asdict(self)
        for key in ("signal_close_time", "expires_at", "exit_at"):
            payload[key] = payload[key].isoformat()
        payload["strategy_version"] = STRATEGY_VERSION
        return json.dumps(payload, ensure_ascii=True)

    @classmethod
    def from_json(cls, raw: str) -> XauSetup:
        payload = json.loads(raw)
        return cls(
            side=payload["side"],
            entry_price=float(payload["entry_price"]),
            stop_loss=float(payload["stop_loss"]),
            take_profit=float(payload["take_profit"]),
            range_high=float(payload["range_high"]),
            range_low=float(payload["range_low"]),
            signal_close_time=datetime.fromisoformat(payload["signal_close_time"]),
            expires_at=datetime.fromisoformat(payload["expires_at"]),
            exit_at=datetime.fromisoformat(payload["exit_at"]),
            atr_pct=payload.get("atr_pct"),
        )


@dataclass(frozen=True)
class XauReplay:
    status: str                      # PENDING | CANCELLED | OPEN | CLOSED
    fill_time: datetime | None = None
    close_time: datetime | None = None
    close_price: float | None = None
    pnl_r: float | None = None       # net of fees
    close_reason: str | None = None  # TP | SL | TIME


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def find_setup(candles: list[Candle], now: datetime, params: XauSessionParams) -> XauSetup | None:
    """Return today's setup if the breakout candle has already closed, else None."""
    now = _as_utc(now)
    if now.weekday() >= 5:
        return None
    day_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    range_start = day_start + timedelta(hours=params.range_start_hour)
    range_end = day_start + timedelta(hours=params.range_end_hour)
    window_end = day_start + timedelta(hours=params.window_end_hour)

    closed = [c for c in candles if _as_utc(c.close_time) <= now]
    asian = [c for c in closed if range_start <= _as_utc(c.open_time) < range_end]
    expected = (range_end - range_start) / CANDLE_INTERVAL
    if not asian or len(asian) < expected * params.min_range_coverage:
        return None
    range_high = max(c.high for c in asian)
    range_low = min(c.low for c in asian)
    if range_high <= range_low:
        return None
    # On a holiday the range can be narrower than the fees: even a trade that hits its target would lose money.
    round_trip_fee = (params.maker_fee + params.taker_fee) * range_high
    if params.rr * (range_high - range_low) < params.min_target_fees * round_trip_fee:
        return None
    # One more day gives the trade time to reach its target; stopping at Friday avoids the weekend gap.
    extra_days = min(params.extra_hold_days, FRIDAY - now.weekday())

    for candle in closed:
        if not range_end <= _as_utc(candle.open_time) < window_end:
            continue
        if candle.close > range_high:
            side, entry, stop_loss = "LONG", range_high, range_low
        elif candle.close < range_low:
            side, entry, stop_loss = "SHORT", range_low, range_high
        else:
            continue
        risk = abs(entry - stop_loss)
        direction = 1 if side == "LONG" else -1
        signal_close = _as_utc(candle.close_time)
        return XauSetup(
            side=side,
            entry_price=entry,
            stop_loss=stop_loss,
            take_profit=entry + direction * risk * params.rr,
            range_high=range_high,
            range_low=range_low,
            signal_close_time=signal_close,
            expires_at=signal_close + CANDLE_INTERVAL * params.fill_candles,
            exit_at=day_start + timedelta(days=extra_days, hours=params.exit_hour),
        )
    return None


def with_atr_stop(setup: XauSetup, atr: float, params: XauSessionParams) -> XauSetup:
    """Move the stop to a volatility-based distance; entry and take profit stay on the Asian range.

    The range height varies a lot from day to day: a range-sized stop is too tight on narrow days
    and loses several times the usual amount on wide ones.
    """
    if atr <= 0:
        raise ValueError(f"ATR must be positive, got {atr}")
    direction = 1 if setup.side == "LONG" else -1
    return replace(setup, stop_loss=round(setup.entry_price - direction * params.stop_atr_mult * atr, 2))


def replay_setup(setup: XauSetup, candles: list[Candle], params: XauSessionParams) -> XauReplay:
    """Deterministically replay a setup over closed candles: fill -> SL/TP -> forced exit.

    Conservative like the backtest: on the fill candle only the SL is checked, and when SL and TP
    are both inside one candle the SL wins.
    """
    long = setup.side == "LONG"
    direction = 1 if long else -1
    entry, stop_loss = setup.entry_price, setup.stop_loss
    risk = abs(entry - stop_loss)
    fee_r = (params.maker_fee + params.taker_fee) * entry / risk
    after = sorted(
        (c for c in candles if _as_utc(c.open_time) > setup.signal_close_time),
        key=lambda c: c.open_time,
    )

    fill_index = None
    for index, candle in enumerate(after):
        if _as_utc(candle.open_time) >= setup.expires_at:
            return XauReplay(status="CANCELLED")
        if (candle.low <= entry) if long else (candle.high >= entry):
            fill_index = index
            break
    if fill_index is None:
        expired = bool(after) and _as_utc(after[-1].close_time) >= setup.expires_at
        return XauReplay(status="CANCELLED" if expired else "PENDING")

    fill_candle = after[fill_index]
    fill_time = _as_utc(fill_candle.open_time)

    def closed(price: float, at: datetime, reason: str) -> XauReplay:
        gross = direction * (price - entry) / risk
        return XauReplay("CLOSED", fill_time, at, price, round(gross - fee_r, 4), reason)

    if (fill_candle.low <= stop_loss) if long else (fill_candle.high >= stop_loss):
        return closed(stop_loss, _as_utc(fill_candle.close_time), "SL")
    for candle in after[fill_index + 1:]:
        if _as_utc(candle.open_time) >= setup.exit_at:
            return closed(candle.open, _as_utc(candle.open_time), "TIME")
        if (candle.low <= stop_loss) if long else (candle.high >= stop_loss):
            return closed(stop_loss, _as_utc(candle.close_time), "SL")
        if (candle.high >= setup.take_profit) if long else (candle.low <= setup.take_profit):
            return closed(setup.take_profit, _as_utc(candle.close_time), "TP")
    return XauReplay(status="OPEN", fill_time=fill_time)
