from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.binance_client import Candle
from src.xau_session_strategy import XauSessionParams, XauSetup, find_setup, replay_setup, with_atr_stop

MONDAY = datetime(2026, 12, 14, tzinfo=UTC)
TUESDAY = MONDAY + timedelta(days=1)
STEP = timedelta(minutes=15)
PARAMS = XauSessionParams(rr=1.0)


def candle(start: datetime, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(start, o, h, l, c, 1.0, start + STEP - timedelta(milliseconds=1))


def asian_session(day: datetime = MONDAY) -> list[Candle]:
    """28 candles 00:00-07:00 ranging between 100 and 110."""
    return [candle(day + STEP * k, 104, 110 if k == 5 else 106, 100 if k == 9 else 103, 105) for k in range(28)]


def quiet_day(range_high: float, range_low: float) -> list[Candle]:
    """An Asian session inside the given range, then a 07:00 candle that closes above it."""
    middle = (range_high + range_low) / 2
    asian = [candle(MONDAY + STEP * k, middle, range_high, range_low, middle) for k in range(28)]
    return asian + [candle(at(MONDAY, 7), middle, range_high + 0.3, middle, range_high + 0.26)]


def at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day + timedelta(hours=hour, minutes=minute)


class FindSetupTest(unittest.TestCase):
    def test_long_breakout_arms_limit_at_range_high(self) -> None:
        candles = asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)]
        setup = find_setup(candles, at(MONDAY, 7, 16), PARAMS)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.side, "LONG")
        self.assertEqual((setup.entry_price, setup.stop_loss, setup.take_profit), (110, 100, 120))
        self.assertEqual(setup.expires_at, at(MONDAY, 8, 45) - timedelta(milliseconds=1))
        self.assertEqual(setup.exit_at, at(TUESDAY, 20))

    def test_short_breakout_arms_limit_at_range_low(self) -> None:
        candles = asian_session() + [candle(at(MONDAY, 7), 105, 105, 97, 98)]
        setup = find_setup(candles, at(MONDAY, 7, 16), PARAMS)
        self.assertEqual((setup.side, setup.entry_price, setup.stop_loss, setup.take_profit), ("SHORT", 100, 110, 90))

    def test_ignores_breakout_candle_that_has_not_closed(self) -> None:
        candles = asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)]
        self.assertIsNone(find_setup(candles, at(MONDAY, 7, 10), PARAMS))

    def test_only_first_breakout_of_the_day_counts(self) -> None:
        candles = asian_session() + [
            candle(at(MONDAY, 7), 105, 106, 97, 98),
            candle(at(MONDAY, 7, 15), 98, 113, 98, 112),
        ]
        self.assertEqual(find_setup(candles, at(MONDAY, 8), PARAMS).side, "SHORT")

    def test_ignores_breakout_after_window(self) -> None:
        candles = asian_session() + [candle(at(MONDAY, 10), 105, 113, 105, 112)]
        self.assertIsNone(find_setup(candles, at(MONDAY, 11), PARAMS))

    def test_exit_is_one_day_later_but_never_after_friday(self) -> None:
        for weekday, signal_offset, exit_offset in (("Monday", 0, 1), ("Thursday", 3, 4), ("Friday", 4, 4)):
            with self.subTest(weekday=weekday):
                day = MONDAY + timedelta(days=signal_offset)
                setup = find_setup(asian_session(day) + [candle(at(day, 7), 105, 113, 105, 112)], at(day, 7, 16), PARAMS)
                self.assertEqual(setup.exit_at, at(MONDAY + timedelta(days=exit_offset), 20))

    def test_skips_weekend(self) -> None:
        saturday = MONDAY - timedelta(days=2)
        candles = asian_session(saturday) + [candle(at(saturday, 7), 105, 113, 105, 112)]
        self.assertIsNone(find_setup(candles, at(saturday, 8), PARAMS))

    def test_skips_day_whose_target_does_not_pay_twice_the_fees(self) -> None:
        # Fees are 0.08% of the price: $2.91 per oz at 3641.59, so the target must be at least $5.83.
        christmas = quiet_day(3641.59, 3638.94)  # 25/12/2026: a target of $2.65, a loss even when it is hit
        self.assertIsNone(find_setup(christmas, at(MONDAY, 7, 16), PARAMS))
        self.assertIsNone(find_setup(quiet_day(3641.59, 3635.80), at(MONDAY, 7, 16), PARAMS))  # $5.79
        self.assertEqual(find_setup(quiet_day(3641.59, 3635.70), at(MONDAY, 7, 16), PARAMS).side, "LONG")  # $5.89

    def test_skips_day_with_missing_asian_candles(self) -> None:
        candles = asian_session()[:20] + [candle(at(MONDAY, 7), 105, 113, 105, 112)]
        self.assertIsNone(find_setup(candles, at(MONDAY, 8), PARAMS))


class AtrStopTest(unittest.TestCase):
    def test_stop_is_an_atr_distance_on_the_losing_side(self) -> None:
        long_setup = find_setup(asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)], at(MONDAY, 7, 16), PARAMS)
        short_setup = find_setup(asian_session() + [candle(at(MONDAY, 7), 105, 105, 97, 98)], at(MONDAY, 7, 16), PARAMS)
        for setup, expected_stop, target in ((long_setup, 98, 120), (short_setup, 112, 90)):
            with self.subTest(side=setup.side):
                moved = with_atr_stop(setup, 20, PARAMS)
                self.assertEqual((moved.stop_loss, moved.take_profit, moved.entry_price), (expected_stop, target, setup.entry_price))

    def test_rejects_non_positive_atr(self) -> None:
        setup = find_setup(asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)], at(MONDAY, 7, 16), PARAMS)
        with self.assertRaises(ValueError):
            with_atr_stop(setup, 0, PARAMS)

    def test_replay_reports_r_of_the_moved_stop(self) -> None:
        # Risk 12 (0.6 x 20), target 10 away: a win pays 10/12 R before fees.
        setup = with_atr_stop(
            find_setup(asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)], at(MONDAY, 7, 16), PARAMS), 20, PARAMS
        )
        candles = [candle(at(MONDAY, 7, 15), 112, 112, 99, 111), candle(at(MONDAY, 7, 30), 111, 121, 110, 120)]
        result = replay_setup(setup, candles, PARAMS)
        self.assertEqual(result.close_reason, "TP")  # low 99 would have hit the old range stop at 100
        self.assertAlmostEqual(result.pnl_r, (10 - (PARAMS.maker_fee + PARAMS.taker_fee) * 110) / 12, places=3)


class ReplaySetupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.setup = find_setup(asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)], at(MONDAY, 7, 16), PARAMS)
        self.fee_r = (PARAMS.maker_fee + PARAMS.taker_fee) * 110 / 10

    def test_setup_json_round_trip(self) -> None:
        self.assertEqual(XauSetup.from_json(self.setup.to_json()), self.setup)

    def test_retest_then_take_profit_wins_net_of_fees(self) -> None:
        candles = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111), candle(at(MONDAY, 7, 30), 111, 121, 110.5, 120)]
        result = replay_setup(self.setup, candles, PARAMS)
        self.assertEqual((result.status, result.close_reason, result.close_price), ("CLOSED", "TP", 120))
        self.assertAlmostEqual(result.pnl_r, 1 - self.fee_r, places=4)

    def test_cancelled_when_not_retested_within_six_candles(self) -> None:
        candles = [candle(at(MONDAY, 7, 15) + STEP * k, 112, 114, 111, 113) for k in range(6)]
        self.assertEqual(replay_setup(self.setup, candles, PARAMS).status, "CANCELLED")

    def test_pending_while_order_window_still_open(self) -> None:
        candles = [candle(at(MONDAY, 7, 15) + STEP * k, 112, 114, 111, 113) for k in range(3)]
        self.assertEqual(replay_setup(self.setup, candles, PARAMS).status, "PENDING")

    def test_fill_candle_through_stop_is_a_loss(self) -> None:
        result = replay_setup(self.setup, [candle(at(MONDAY, 7, 15), 112, 112, 99, 101)], PARAMS)
        self.assertEqual((result.status, result.close_reason), ("CLOSED", "SL"))
        self.assertAlmostEqual(result.pnl_r, -1 - self.fee_r, places=4)

    def test_stop_wins_when_sl_and_tp_share_a_candle(self) -> None:
        candles = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111), candle(at(MONDAY, 7, 30), 111, 121, 99, 105)]
        self.assertEqual(replay_setup(self.setup, candles, PARAMS).close_reason, "SL")

    def test_open_trade_is_held_overnight_then_closed_at_20_utc_the_next_day(self) -> None:
        candles = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111)]
        candles += [candle(at(MONDAY, 7, 30) + STEP * k, 112, 114, 111, 113) for k in range(147)]  # up to Tuesday 20:15
        self.assertEqual(replay_setup(self.setup, candles[:-1], PARAMS).status, "OPEN")
        result = replay_setup(self.setup, candles, PARAMS)
        self.assertEqual((result.status, result.close_reason, result.close_time), ("CLOSED", "TIME", at(TUESDAY, 20)))
        self.assertAlmostEqual(result.pnl_r, 0.2 - self.fee_r, places=4)

    def test_target_hit_on_the_next_day_counts(self) -> None:
        candles = [
            candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111),
            candle(at(MONDAY, 7, 30), 111, 115, 108, 112),
            candle(at(TUESDAY, 9), 112, 121, 111, 120),
        ]
        result = replay_setup(self.setup, candles, PARAMS)
        self.assertEqual((result.close_reason, result.close_price), ("TP", 120))

    def test_open_after_fill_without_exit(self) -> None:
        candles = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111), candle(at(MONDAY, 7, 30), 111, 115, 108, 112)]
        result = replay_setup(self.setup, candles, PARAMS)
        self.assertEqual((result.status, result.fill_time), ("OPEN", at(MONDAY, 7, 15)))


if __name__ == "__main__":
    unittest.main()
