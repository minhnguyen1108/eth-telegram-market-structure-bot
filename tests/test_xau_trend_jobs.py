from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.jobs import evaluate_xau_trend_trades, run_trade_evaluation, scan_xau_trend
from src.xau_trend_strategy import DailyBar
from test_xau_trend_strategy import flat_bars, next_day

FAKE_SETTINGS = SimpleNamespace(
    xau_session_symbol="XAUUSDT",
    xau_session_enabled=False,
    xau_trend_lookback=20,
    xau_trend_atr_mult=2.0,
    telegram_bot_token="token",
    telegram_chat_id="chat",
    bitget_api_key="",
    bitget_api_secret="",
    bitget_api_passphrase="",
    ai_trade_analysis_enabled=False,
    openai_api_key="",
)


def breakout_history() -> list[DailyBar]:
    """25 flat bars (ATR 2) then a close above the 20-bar high: LONG at 105, stop 101."""
    bars = flat_bars(25)
    bars.append(DailyBar(next_day(bars), 100, 106, 100, 105))
    return bars


def utc(bar: DailyBar, days: int = 1) -> datetime:
    return datetime(bar.day.year, bar.day.month, bar.day.day, tzinfo=UTC) + timedelta(days=days, hours=1)


class FakeStorage:
    def __init__(self) -> None:
        self.signals = []
        self.insights = []

    def init(self) -> None:
        pass

    def list_open_trades(self):
        return [s for s in self.signals if s.status == "OPEN"]

    def list_closed_trades(self):
        return [s for s in self.signals if s.status == "CLOSED"]

    def latest_duplicate(self, symbol, side, trigger_time, timeframe) -> bool:
        return any(s.side == side and s.signal_time == trigger_time and s.timeframe == timeframe for s in self.signals)

    def create_trade_signal(self, signal):
        signal.id = len(self.signals) + 1
        self.signals.append(signal)
        return signal

    def update_trade_signal(self, signal):
        return signal

    def upsert_strategy_insight(self, insight):
        self.insights.append(insight)
        return insight


class XauTrendJobsTest(unittest.TestCase):
    def scan(self, storage, bars, now):
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.send_telegram_message") as telegram,
            patch("src.jobs.BitgetClient") as bitget,
        ):
            created = scan_xau_trend(storage, now=now, bars=bars)
        bitget.assert_not_called()  # paper mode must never touch the exchange
        return created, telegram

    def evaluate(self, storage, bars):
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.load_xau_daily_bars", return_value=bars),
            patch("src.jobs.send_telegram_message") as telegram,
        ):
            closed = evaluate_xau_trend_trades(storage, storage.list_open_trades())
        return closed, telegram

    def test_scan_opens_one_paper_position_and_dedupes(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        created, telegram = self.scan(storage, bars, utc(bars[-1]))
        again, telegram_again = self.scan(storage, bars, utc(bars[-1]))

        self.assertEqual((created, again), ([1], []))
        signal = storage.signals[0]
        self.assertEqual((signal.status, signal.side, signal.entry_price, signal.stop_loss), ("OPEN", "LONG", 105, 101))
        self.assertEqual((signal.strategy_version, signal.timeframe, signal.bitget_order_status), ("xau_d1_trend", "1d", "PAPER"))
        self.assertIn("Xu hướng D1", telegram.call_args.args[2])
        telegram_again.assert_not_called()

    def test_scan_skips_when_a_position_is_open_even_after_new_breakout(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        self.scan(storage, bars, utc(bars[-1]))
        storage.signals[0].side = "SHORT"  # make the duplicate check irrelevant
        bars.append(DailyBar(next_day(bars), 105, 112, 105, 111))
        created, _ = self.scan(storage, bars, utc(bars[-1]))
        self.assertEqual(created, [])

    def test_breakdown_opens_no_short_and_sends_nothing(self) -> None:
        storage, bars = FakeStorage(), flat_bars(25)
        bars.append(DailyBar(next_day(bars), 100, 100, 94, 95))  # closes below the 20-bar low
        created, telegram = self.scan(storage, bars, utc(bars[-1]))
        self.assertEqual((created, storage.signals), ([], []))
        telegram.assert_not_called()

    def test_stale_daily_feed_does_not_open_a_position(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        created, telegram = self.scan(storage, bars, utc(bars[-1], days=6))
        self.assertEqual(created, [])
        telegram.assert_not_called()

    def test_evaluate_trails_stop_then_closes(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        self.scan(storage, bars, utc(bars[-1]))

        bars.append(DailyBar(next_day(bars), 105, 111, 105, 110))
        closed, telegram = self.evaluate(storage, bars)
        trade = storage.signals[0]
        self.assertEqual(closed, [])
        self.assertGreater(trade.stop_loss, 101)
        self.assertIn("dời SL", telegram.call_args.args[2])
        trailed_stop = trade.stop_loss

        closed, telegram = self.evaluate(storage, bars)  # same bars: nothing new
        self.assertEqual((closed, trade.stop_loss), ([], trailed_stop))
        telegram.assert_not_called()

        bars.append(DailyBar(next_day(bars), 109, 109, 100, 101))
        closed, _ = self.evaluate(storage, bars)
        self.assertEqual([t.id for t in closed], [1])
        self.assertEqual((trade.status, trade.close_price), ("CLOSED", trailed_stop))
        self.assertAlmostEqual(trade.pnl_r, (trailed_stop - 105) / 4 - 2 * 0.0006 * 105 / 4, places=4)

    def test_evaluate_skips_when_history_does_not_reach_last_day(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        self.scan(storage, bars, utc(bars[-1]))
        later = [DailyBar(next_day(bars) + timedelta(days=7), 100, 101, 90, 91)]
        closed, telegram = self.evaluate(storage, later)
        self.assertEqual((closed, storage.signals[0].status), ([], "OPEN"))
        telegram.assert_not_called()

    def test_run_trade_evaluation_keeps_trend_trades_off_the_binance_path(self) -> None:
        storage, bars = FakeStorage(), breakout_history()
        self.scan(storage, bars, utc(bars[-1]))
        bars.append(DailyBar(next_day(bars), 104, 104, 99, 100))
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.init_storage", return_value=storage),
            patch("src.jobs.load_xau_daily_bars", return_value=bars),
            patch("src.jobs.fetch_klines", side_effect=AssertionError("trend trade sent to Binance")),
            patch("src.jobs.send_telegram_message") as telegram,
        ):
            result = run_trade_evaluation()
        self.assertIn("Closed now: 1", result)
        self.assertIn("Chạm trailing stop", telegram.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
