from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.jobs import run_daily_summary
from src.models import TradeSignal


def closed(trade_id: int, strategy_version: str, outcome: str, pnl_r: float, setup_json: str = "{}") -> TradeSignal:
    return TradeSignal(
        id=trade_id, symbol="X", timeframe="15m", side="LONG", status="CLOSED", bias="b",
        strategy_version=strategy_version, signal_time=datetime(2026, 12, 16, 9), entry_price=1, stop_loss=0.9,
        take_profit=1.1, risk_reward=1, signal_score=0, reason="", setup_json=setup_json, outcome=outcome, pnl_r=pnl_r,
        close_time=datetime(2026, 12, 16, 12),
    )


class FakeStorage:
    def __init__(self, trades: list[TradeSignal]) -> None:
        self.trades = trades
        self.summary = None

    def init(self) -> None:
        pass

    def list_closed_trades_between(self, start_local, end_local):
        return self.trades

    def upsert_daily_summary(self, summary):
        self.summary = summary
        return summary


class DailySummarySplitTest(unittest.TestCase):
    def run_summary(self, trades, xau_enabled: bool):
        storage = FakeStorage(trades)
        fake_settings = SimpleNamespace(
            timezone="Asia/Bangkok", telegram_bot_token="t", telegram_chat_id="c", xau_session_enabled=xau_enabled,
            xau_trend_enabled=False, xau_session_min_atr_pct=1.4,
        )
        with (
            patch("src.jobs.settings", fake_settings),
            patch("src.jobs.get_storage", return_value=storage),
            patch("src.jobs.send_telegram_message") as telegram,
        ):
            run_daily_summary()
        return storage, [call.args[2] for call in telegram.call_args_list]

    def test_xau_paper_trades_are_reported_separately_and_not_stored(self) -> None:
        trades = [
            closed(1, "intraday", "WIN", 2.0),
            closed(2, "intraday", "LOSS", -1.0),
            closed(3, "xau_london_bo", "WIN", 0.9),
        ]
        storage, messages = self.run_summary(trades, xau_enabled=True)

        self.assertEqual((storage.summary.total_trades, storage.summary.total_r), (2, 1.0))
        self.assertEqual(len(messages), 2)
        self.assertIn("Tổng lệnh: 2", messages[0])
        self.assertIn("XAU London (PAPER", messages[1])
        self.assertIn("Tổng lệnh: 1", messages[1])
        self.assertIn("Tổng R: 0.90", messages[1])

    def test_xau_report_splits_atr_groups_and_trend(self) -> None:
        trades = [
            closed(1, "intraday", "WIN", 2.0),
            closed(2, "xau_london_bo", "WIN", 0.9, '{"atr_pct": 2.1}'),
            closed(3, "xau_london_bo", "LOSS", -1.1, '{"atr_pct": 1.0}'),
            closed(4, "xau_d1_trend", "WIN", 3.2),
        ]
        storage, messages = self.run_summary(trades, xau_enabled=False)

        self.assertEqual((storage.summary.total_trades, storage.summary.total_r), (1, 2.0))
        self.assertEqual(len(messages), 2)
        self.assertIn("Đạt lọc ATR >= 1.40%: 1 lệnh, +0.90R", messages[1])
        self.assertIn("Biến động thấp (chỉ theo dõi): 1 lệnh, -1.10R", messages[1])
        self.assertIn("XAU Xu hướng D1", messages[1])
        self.assertIn("Tổng R: 3.20", messages[1])

    def test_no_xau_report_when_disabled_and_no_xau_trades(self) -> None:
        _, messages = self.run_summary([closed(1, "intraday", "WIN", 2.0)], xau_enabled=False)
        self.assertEqual(len(messages), 1)


if __name__ == "__main__":
    unittest.main()
