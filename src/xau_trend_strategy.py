"""XAU D1 trend-following (Donchian breakout + ATR trailing stop), paper mode.

Rules (UTC weekday daily bars built from intraday candles; Saturday/Sunday are ignored):
1. LONG entry at the daily close when it breaks the high of the previous `lookback` bars. No shorts.
2. Initial risk = atr_mult * ATR(atr_period) measured on the bars BEFORE the signal bar.
3. Stop trails on each later close: close - atr_mult * ATR, it only moves in the trade's favour.
4. Exit when a bar touches the stop (gap-through fills at the open). No take profit. One position at a time.

Backtest (lookback 20, 2x ATR, taker fees, no funding): gold futures 2000-2026 163 longs, +0.41R/trade (shorts
-0.28R/trade over 129 trades, hence LONG only); PAXGUSDT 9/2020-11/2026 28 longs, +0.84R/trade.
The module is pure so the live bot and the backtest share the same rules. It also hosts the daily ATR helper
used to tag London-breakout setups.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta

from src.binance_client import Candle

STRATEGY_VERSION = "xau_d1_trend"
TIMEFRAME = "1d"
ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class TrendParams:
    lookback: int = 20
    atr_period: int = 14
    atr_mult: float = 2.0
    taker_fee: float = 0.0006  # market entry at the close and stop exit, both taker


@dataclass(frozen=True)
class DailyBar:
    day: date
    open: float
    high: float
    low: float
    close: float


def daily_bars(candles: list[Candle]) -> list[DailyBar]:
    """Aggregate closed intraday candles into complete UTC weekday bars, oldest first."""
    groups: dict[date, list[Candle]] = {}
    for candle in sorted(candles, key=lambda item: item.open_time):
        day = candle.open_time.astimezone(UTC).date()
        if day.weekday() < 5:
            groups.setdefault(day, []).append(candle)
    bars = []
    for day, group in sorted(groups.items()):
        day_end = datetime(day.year, day.month, day.day, tzinfo=UTC) + ONE_DAY
        if group[-1].close_time.astimezone(UTC) < day_end - timedelta(seconds=1):
            continue  # the day is still forming (or its last candle is missing)
        bars.append(DailyBar(day, group[0].open, max(c.high for c in group), min(c.low for c in group), group[-1].close))
    return bars


def average_true_range(bars: list[DailyBar], index: int, period: int) -> float | None:
    """ATR over the `period` bars before `index` (bar `index` itself is excluded)."""
    if index - period < 1 or index > len(bars):
        return None
    ranges = [
        max(bars[k].high, bars[k - 1].close) - min(bars[k].low, bars[k - 1].close)
        for k in range(index - period, index)
    ]
    return statistics.mean(ranges)


def atr_before(bars: list[DailyBar], day: date, period: int = 14) -> tuple[float, float] | None:
    """(ATR in price units, ATR as % of the last close), using only bars strictly before `day`."""
    index = next((i for i, bar in enumerate(bars) if bar.day >= day), len(bars))
    atr = average_true_range(bars, index, period)
    if atr is None:
        return None
    return atr, 100 * atr / bars[index - 1].close


@dataclass(frozen=True)
class TrendPosition:
    side: str
    entry_price: float
    initial_risk: float
    stop_loss: float
    signal_day: date
    last_day: date  # last bar already applied to the trailing stop

    def to_json(self) -> str:
        payload = asdict(self)
        payload["signal_day"] = self.signal_day.isoformat()
        payload["last_day"] = self.last_day.isoformat()
        payload["strategy_version"] = STRATEGY_VERSION
        return json.dumps(payload, ensure_ascii=True)

    @classmethod
    def from_json(cls, raw: str) -> TrendPosition:
        payload = json.loads(raw)
        return cls(
            side=payload["side"],
            entry_price=float(payload["entry_price"]),
            initial_risk=float(payload["initial_risk"]),
            stop_loss=float(payload["stop_loss"]),
            signal_day=date.fromisoformat(payload["signal_day"]),
            last_day=date.fromisoformat(payload["last_day"]),
        )


@dataclass(frozen=True)
class TrendUpdate:
    position: TrendPosition
    closed: bool = False
    close_day: date | None = None
    close_price: float | None = None
    pnl_r: float | None = None  # net of fees


def find_entry(bars: list[DailyBar], params: TrendParams) -> TrendPosition | None:
    """LONG entry signal on the LAST complete bar, or None."""
    index = len(bars) - 1
    if index < params.lookback:
        return None
    atr = average_true_range(bars, index, params.atr_period)
    if atr is None or atr <= 0:
        return None
    window = bars[index - params.lookback:index]
    bar = bars[index]
    # Breakdowns are ignored on purpose: over 26 years of gold data this rule lost money on shorts.
    if bar.close <= max(item.high for item in window):
        return None
    risk = params.atr_mult * atr
    return TrendPosition("LONG", bar.close, risk, bar.close - risk, bar.day, bar.day)


def advance(position: TrendPosition, bars: list[DailyBar], params: TrendParams) -> TrendUpdate:
    """Apply every bar after `position.last_day`: stop check first, then trail on the close.

    Both sides are handled, so a SHORT recorded before the LONG-only rule can still trail and close.
    """
    direction = 1 if position.side == "LONG" else -1
    fee_r = 2 * params.taker_fee * position.entry_price / position.initial_risk
    stop = position.stop_loss
    last_day = position.last_day
    for index, bar in enumerate(bars):
        if bar.day <= position.last_day:
            continue
        hit = bar.low <= stop if direction == 1 else bar.high >= stop
        if hit:
            price = min(bar.open, stop) if direction == 1 else max(bar.open, stop)
            pnl_r = direction * (price - position.entry_price) / position.initial_risk - fee_r
            closed_position = replace(position, stop_loss=stop, last_day=bar.day)
            return TrendUpdate(closed_position, True, bar.day, price, round(pnl_r, 4))
        atr = average_true_range(bars, index, params.atr_period)
        if atr is not None:
            trail = bar.close - direction * params.atr_mult * atr
            stop = max(stop, trail) if direction == 1 else min(stop, trail)
        last_day = bar.day
    return TrendUpdate(replace(position, stop_loss=stop, last_day=last_day))
