from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.jobs import evaluate_xau_trades, format_closed_trade_detail, scan_xau_session, sync_xau_live
from src.xau_trend_strategy import DailyBar
from test_xau_session_strategy import MONDAY, STEP, TUESDAY, asian_session, at, candle, quiet_day

FAKE_SETTINGS = SimpleNamespace(
    xau_session_symbol="XAUUSDT",
    xau_session_rr=1.0,
    xau_session_min_atr_pct=1.4,
    telegram_bot_token="token",
    telegram_chat_id="chat",
    bitget_api_key="",
    bitget_api_secret="",
    bitget_api_passphrase="",
)
BREAKOUT_DAY = asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)]


def daily_history(spread: float) -> list[DailyBar]:
    """20 weekday bars before MONDAY at price 100: ATR% = 2 * spread."""
    bars, day = [], MONDAY.date() - timedelta(days=1)
    while len(bars) < 20:
        if day.weekday() < 5:
            bars.append(DailyBar(day, 100, 100 + spread, 100 - spread, 100))
        day -= timedelta(days=1)
    return bars[::-1]


class FakeStorage:
    def __init__(self) -> None:
        self.signals = []

    def latest_duplicate(self, symbol, side, trigger_time, timeframe) -> bool:
        return any(s.symbol == symbol and s.side == side and s.signal_time == trigger_time for s in self.signals)

    def create_trade_signal(self, signal):
        signal.id = len(self.signals) + 1
        self.signals.append(signal)
        return signal

    def update_trade_signal(self, signal):
        return signal


class XauSessionJobsTest(unittest.TestCase):
    def scan(self, storage, candles, now, bars=None):
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.fetch_xau_candles", return_value=candles),
            patch("src.jobs.send_telegram_message") as telegram,
            patch("src.jobs.BitgetClient") as bitget,
        ):
            created = scan_xau_session(storage, now=now, bars=bars if bars is not None else [])
        bitget.assert_not_called()  # paper mode must never touch the exchange
        return created, telegram

    def evaluate(self, storage, candles):
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.fetch_xau_candles", return_value=candles),
            patch("src.jobs.send_telegram_message") as telegram,
        ):
            closed = evaluate_xau_trades(storage, list(storage.signals))
        return closed, telegram

    def test_scan_creates_one_pending_paper_signal_per_breakout(self) -> None:
        storage = FakeStorage()
        created, telegram = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        again, telegram_again = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 31))

        self.assertEqual((created, again), ([1], []))
        signal = storage.signals[0]
        self.assertEqual((signal.status, signal.bitget_order_status, signal.entry_price), ("PENDING", "PAPER", 110))
        self.assertTrue(signal.telegram_sent)
        self.assertIn("PAPER", telegram.call_args.args[2])
        self.assertIn("Đóng bắt buộc: 03:00 16/12", telegram.call_args.args[2])  # Tuesday 20:00 UTC, local time
        telegram_again.assert_not_called()

    def test_setup_found_after_expiry_is_not_announced(self) -> None:
        storage = FakeStorage()
        created, telegram = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 9))
        self.assertEqual((created, storage.signals), ([], []))
        telegram.assert_not_called()

    def test_day_whose_target_cannot_pay_the_fees_is_ignored(self) -> None:
        storage = FakeStorage()
        created, telegram = self.scan(storage, quiet_day(3641.59, 3638.94), at(MONDAY, 7, 16), bars=daily_history(1.0))
        self.assertEqual((created, storage.signals), ([], []))
        telegram.assert_not_called()

    def test_atr_tag_is_stored_and_shown(self) -> None:
        for spread, label in ((1.0, "ĐẠT"), (0.5, "BIẾN ĐỘNG THẤP")):
            storage = FakeStorage()
            _, telegram = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16), bars=daily_history(spread))
            self.assertIn(f'"atr_pct": {2 * spread}', storage.signals[0].setup_json)
            self.assertIn(label, telegram.call_args.args[2])
            self.assertIn("0.01 lot", telegram.call_args.args[2])

    def test_stop_uses_daily_atr_while_target_stays_on_the_range(self) -> None:
        # Asian range 100-110, daily ATR 2 -> stop 0.6 x 2 below the 110 edge, target one range above it.
        storage = FakeStorage()
        _, telegram = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16), bars=daily_history(1.0))
        signal = storage.signals[0]
        self.assertEqual((signal.entry_price, signal.stop_loss, signal.take_profit), (110, 108.8, 120))
        self.assertEqual(signal.risk_reward, 8.33)
        self.assertIn('"stop_loss": 108.8', signal.setup_json)  # the evaluator replays from setup_json
        self.assertIn("SL: 108.80 (0.6 x ATR ngày)", telegram.call_args.args[2])

    def test_missing_daily_history_does_not_block_the_setup(self) -> None:
        storage = FakeStorage()
        created, telegram = self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16), bars=[])
        self.assertEqual(created, [1])
        self.assertIn("không có dữ liệu", telegram.call_args.args[2])
        self.assertEqual(storage.signals[0].stop_loss, 100)  # paper falls back to the opposite edge

    def test_pending_trade_fills_then_closes_at_take_profit(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))

        fill = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111)]
        closed, telegram = self.evaluate(storage, BREAKOUT_DAY + fill)
        self.assertEqual((closed, storage.signals[0].status), ([], "OPEN"))
        self.assertIn("đã khớp", telegram.call_args.args[2])

        tp = [candle(at(MONDAY, 7, 30), 111, 121, 110.5, 120)]
        closed, telegram = self.evaluate(storage, BREAKOUT_DAY + fill + tp)
        trade = storage.signals[0]
        self.assertEqual([t.id for t in closed], [1])
        self.assertEqual((trade.status, trade.outcome, trade.close_price), ("CLOSED", "WIN", 120))
        self.assertLess(trade.pnl_r, 1.0)  # fees are deducted
        telegram.assert_not_called()  # the closed summary is sent by run_trade_evaluation

    def test_new_signal_is_taken_while_yesterdays_trade_is_still_open(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        # Filled on Monday at 110 (SL 100, TP 120), then neither is touched until Tuesday's exit hour.
        monday = [candle(at(MONDAY, 7, 15), 112, 112, 109.5, 111)]
        monday += [candle(at(MONDAY, 7, 30) + STEP * k, 112, 113, 109, 111) for k in range(66)]
        tuesday = [candle(TUESDAY + STEP * k, 110, 112, 108, 110) for k in range(28)]
        tuesday += [candle(at(TUESDAY, 7), 110, 114, 110, 113.5)]
        history = BREAKOUT_DAY + monday + tuesday

        created, _ = self.scan(storage, history, at(TUESDAY, 7, 16))
        self.assertEqual(created, [2])

        until_exit = [candle(at(TUESDAY, 7, 15) + STEP * k, 113, 114, 111, 113) for k in range(52)]  # last one opens 20:00
        closed, _ = self.evaluate(storage, history + until_exit)
        self.assertEqual([trade.id for trade in closed], [1])
        self.assertEqual([signal.status for signal in storage.signals], ["CLOSED", "OPEN"])
        self.assertIn("Hết giờ giữ lệnh", format_closed_trade_detail(closed[0]))

    def test_pending_trade_is_cancelled_without_retest(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        no_retest = [candle(at(MONDAY, 7, 15) + STEP * k, 112, 114, 111, 113) for k in range(6)]

        closed, telegram = self.evaluate(storage, BREAKOUT_DAY + no_retest)

        self.assertEqual((closed, storage.signals[0].status), ([], "CANCELLED"))
        self.assertIn("huỷ", telegram.call_args.args[2])

    def test_live_order_only_on_days_that_pass_the_atr_filter(self) -> None:
        live_settings = SimpleNamespace(
            **{**vars(FAKE_SETTINGS), "bitget_api_key": "k", "bitget_api_secret": "s", "bitget_api_passphrase": "p"}
        )
        for spread, expect_live in ((1.0, True), (0.5, False)):
            storage = FakeStorage()
            with (
                patch("src.jobs.settings", live_settings),
                patch("src.jobs.fetch_xau_candles", return_value=BREAKOUT_DAY),
                patch("src.jobs.send_telegram_message") as telegram,
                patch("src.jobs.start_xau_live", return_value="LIVE: Limit") as start_live,
            ):
                scan_xau_session(storage, now=at(MONDAY, 7, 16), bars=daily_history(spread))
            self.assertEqual(start_live.called, expect_live)
            if expect_live:
                self.assertEqual(start_live.call_args.kwargs["limit_price"], 110)
                self.assertAlmostEqual(start_live.call_args.kwargs["risk_per_oz"], 1.2)
                self.assertIn("LIVE: Limit", telegram.call_args.args[2])
            else:
                self.assertIn("LIVE: bỏ qua, biến động thấp", telegram.call_args.args[2])

    def test_live_sync_needs_credentials(self) -> None:
        storage = FakeStorage()  # has no list_live_trades: calling it would raise
        with patch("src.jobs.settings", FAKE_SETTINGS):
            sync_xau_live(storage)

    def test_trade_is_skipped_when_history_does_not_reach_signal(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        late = [candle(at(MONDAY, 9) + STEP * k, 112, 114, 108, 113) for k in range(4)]

        closed, telegram = self.evaluate(storage, late)

        self.assertEqual((closed, storage.signals[0].status), ([], "PENDING"))
        telegram.assert_not_called()


if __name__ == "__main__":
    unittest.main()
