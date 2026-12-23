from __future__ import annotations

import sys
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.binance_client import Candle
from src.xau_trend_strategy import (
    DailyBar,
    TrendParams,
    TrendPosition,
    advance,
    atr_before,
    average_true_range,
    daily_bars,
    find_entry,
)

PARAMS = TrendParams(lookback=5, atr_period=3, atr_mult=2.0, taker_fee=0.0)
START = date(2026, 11, 2)  # a Monday


def weekdays(count: int, start: date = START) -> list[date]:
    days, day = [], start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def flat_bars(count: int, price: float = 100.0, spread: float = 1.0) -> list[DailyBar]:
    """Range-bound bars: every true range equals 2 * spread."""
    return [DailyBar(day, price, price + spread, price - spread, price) for day in weekdays(count)]


def next_day(bars: list[DailyBar]) -> date:
    return weekdays(1, bars[-1].day + timedelta(days=1))[0]


class DailyBarsTest(unittest.TestCase):
    def candle(self, start: datetime, o: float, h: float, l: float, c: float) -> Candle:
        return Candle(start, o, h, l, c, 1.0, start + timedelta(hours=4) - timedelta(milliseconds=1))

    def test_aggregates_weekdays_and_drops_weekend_and_forming_day(self) -> None:
        friday = datetime(2026, 12, 11, tzinfo=UTC)
        candles = [self.candle(friday + timedelta(hours=4 * k), 10 + k, 20 + k, 5 + k, 11 + k) for k in range(6)]
        candles += [self.candle(friday + timedelta(days=1, hours=4 * k), 50, 60, 40, 55) for k in range(6)]  # Saturday
        candles += [self.candle(friday + timedelta(days=3, hours=4 * k), 30, 31, 29, 30) for k in range(3)]  # Monday, forming

        bars = daily_bars(candles)

        self.assertEqual(bars, [DailyBar(date(2026, 12, 11), 10, 25, 5, 16)])


class AtrTest(unittest.TestCase):
    def test_atr_excludes_the_bar_at_index(self) -> None:
        bars = flat_bars(4) + [DailyBar(next_day(flat_bars(4)), 100, 200, 0, 100)]
        self.assertEqual(average_true_range(bars, 4, 3), 2.0)
        self.assertIsNone(average_true_range(bars, 3, 3))  # needs a close before the first range

    def test_atr_pct_uses_previous_close(self) -> None:
        bars = flat_bars(6)
        atr, atr_pct = atr_before(bars, bars[5].day, period=3)
        self.assertAlmostEqual(atr, 2.0)
        self.assertAlmostEqual(atr_pct, 2.0)
        self.assertIsNone(atr_before(bars, bars[2].day, period=3))


class FindEntryTest(unittest.TestCase):
    def test_long_breakout_sets_stop_at_two_atr(self) -> None:
        bars = flat_bars(6)
        bars.append(DailyBar(next_day(bars), 100, 106, 100, 105))

        position = find_entry(bars, PARAMS)

        self.assertEqual((position.side, position.entry_price, position.initial_risk, position.stop_loss), ("LONG", 105, 4.0, 101))
        self.assertEqual(position.signal_day, bars[-1].day)

    def test_breakdown_opens_no_short(self) -> None:
        bars = flat_bars(6)
        bars.append(DailyBar(next_day(bars), 100, 100, 94, 95))
        self.assertIsNone(find_entry(bars, PARAMS))

    def test_no_entry_inside_channel_or_without_history(self) -> None:
        self.assertIsNone(find_entry(flat_bars(8), PARAMS))
        self.assertIsNone(find_entry(flat_bars(3), PARAMS))


class AdvanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bars = flat_bars(6)
        self.bars.append(DailyBar(next_day(self.bars), 100, 106, 100, 105))
        self.position = find_entry(self.bars, PARAMS)

    def add(self, o: float, h: float, l: float, c: float) -> None:
        self.bars.append(DailyBar(next_day(self.bars), o, h, l, c))

    def test_stop_trails_up_and_never_down(self) -> None:
        self.add(105, 111, 105, 110)
        update = advance(self.position, self.bars, PARAMS)
        self.assertFalse(update.closed)
        atr = average_true_range(self.bars, len(self.bars) - 1, 3)
        self.assertAlmostEqual(update.position.stop_loss, 110 - 2 * atr)
        self.assertEqual(update.position.last_day, self.bars[-1].day)

        self.add(110, 110, 104, 104)  # pullback above the stop: stop stays
        later = advance(update.position, self.bars, PARAMS)
        self.assertEqual(later.position.stop_loss, update.position.stop_loss)

    def test_stop_hit_closes_at_stop_and_gap_closes_at_open(self) -> None:
        self.add(104, 104, 100, 101)
        update = advance(self.position, self.bars, PARAMS)
        self.assertTrue(update.closed)
        self.assertEqual((update.close_price, update.pnl_r), (101, -1.0))

        self.bars[-1] = DailyBar(self.bars[-1].day, 98, 99, 97, 98)  # gap below the stop
        gap = advance(self.position, self.bars, PARAMS)
        self.assertEqual((gap.close_price, gap.pnl_r), (98, -1.75))

    def test_short_recorded_before_the_long_only_rule_still_trails_and_closes(self) -> None:
        bars = flat_bars(7)
        short = TrendPosition("SHORT", 100, 4.0, 104, bars[-1].day, bars[-1].day)
        bars.append(DailyBar(next_day(bars), 100, 100, 94, 95))
        trailed = advance(short, bars, PARAMS)
        self.assertEqual((trailed.closed, trailed.position.stop_loss), (False, 99))  # 95 + 2 x ATR 2

        bars.append(DailyBar(next_day(bars), 96, 100, 95, 99))
        closed = advance(trailed.position, bars, PARAMS)
        self.assertEqual((closed.closed, closed.close_price, closed.pnl_r), (True, 99, 0.25))

    def test_fees_are_deducted(self) -> None:
        self.add(104, 104, 100, 101)
        update = advance(self.position, self.bars, TrendParams(lookback=5, atr_period=3, atr_mult=2.0))
        self.assertLess(update.pnl_r, -1.0)

    def test_no_new_bar_returns_same_position(self) -> None:
        self.assertEqual(advance(self.position, self.bars, PARAMS).position, self.position)

    def test_json_round_trip(self) -> None:
        self.assertEqual(TrendPosition.from_json(self.position.to_json()), self.position)


if __name__ == "__main__":
    unittest.main()
