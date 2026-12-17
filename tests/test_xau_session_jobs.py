from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.jobs import evaluate_xau_trades, scan_xau_session
from test_xau_session_strategy import MONDAY, STEP, asian_session, at, candle

FAKE_SETTINGS = SimpleNamespace(
    xau_session_symbol="XAUUSDT",
    xau_session_rr=1.0,
    telegram_bot_token="token",
    telegram_chat_id="chat",
)
BREAKOUT_DAY = asian_session() + [candle(at(MONDAY, 7), 105, 113, 105, 112)]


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
    def scan(self, storage, candles, now):
        with (
            patch("src.jobs.settings", FAKE_SETTINGS),
            patch("src.jobs.fetch_xau_candles", return_value=candles),
            patch("src.jobs.send_telegram_message") as telegram,
            patch("src.jobs.BitgetClient") as bitget,
        ):
            created = scan_xau_session(storage, now=now)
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
        telegram_again.assert_not_called()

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

    def test_pending_trade_is_cancelled_without_retest(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        no_retest = [candle(at(MONDAY, 7, 15) + STEP * k, 112, 114, 111, 113) for k in range(6)]

        closed, telegram = self.evaluate(storage, BREAKOUT_DAY + no_retest)

        self.assertEqual((closed, storage.signals[0].status), ([], "CANCELLED"))
        self.assertIn("huỷ", telegram.call_args.args[2])

    def test_trade_is_skipped_when_history_does_not_reach_signal(self) -> None:
        storage = FakeStorage()
        self.scan(storage, BREAKOUT_DAY, at(MONDAY, 7, 16))
        late = [candle(at(MONDAY, 9) + STEP * k, 112, 114, 108, 113) for k in range(4)]

        closed, telegram = self.evaluate(storage, late)

        self.assertEqual((closed, storage.signals[0].status), ([], "PENDING"))
        telegram.assert_not_called()


if __name__ == "__main__":
    unittest.main()
