from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bitget_client import BitgetOrderResult
from src.models import TradeSignal
from src.xau_live import (
    LIVE_CANCELLED,
    LIVE_CLOSED,
    LIVE_FAILED,
    LIVE_OPEN,
    LIVE_PENDING,
    LIVE_SKIPPED,
    LiveCheckError,
    LiveConfig,
    LiveLeg,
    LIVE_ORDER_SIZE_OZ,
    LiveTimes,
    check_account,
    open_leg,
    sync_leg,
)

CONFIG = LiveConfig(
    symbol="XAUUSDT", product_type="USDT-FUTURES", margin_mode="isolated", margin_coin="USDT",
    size=LIVE_ORDER_SIZE_OZ,
)
NOW = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
LONDON_TIMES = LiveTimes(expires_at=NOW + timedelta(hours=1), exit_at=NOW + timedelta(hours=12))
TREND_TIMES = LiveTimes(follow_paper_close=True)


class FakeClient:
    """Records every call; order and plan state is scripted per test."""

    def __init__(self, *, pos_mode: str = "hedge_mode", leverage: str = "5", equity: str = "10000") -> None:
        self.account = {"posMode": pos_mode, "isolatedLongLever": leverage, "isolatedShortLever": leverage,
                        "accountEquity": equity}
        self.orders: list[dict] = []
        self.order_states: list[dict] = [{"state": "filled", "baseVolume": "1", "priceAvg": "3690.4"}]
        self.plans: list[dict] = []
        self.pending: set[str] = set()
        self.cancelled_orders: list[str] = []
        self.cancelled_plans: list[str] = []
        self.modified: list[dict] = []
        self.fail_plan_type: str | None = None
        self.fail_close = False

    def get_account(self, **_):
        return self.account

    def place_order(self, **kwargs):
        if kwargs["trade_side"] == "close" and self.fail_close:
            raise RuntimeError("close rejected")
        self.orders.append(kwargs)
        return BitgetOrderResult(order_id=f"o{len(self.orders)}", client_oid=kwargs["client_oid"], raw_response={})

    def get_order(self, **_):
        return self.order_states.pop(0) if len(self.order_states) > 1 else self.order_states[0]

    def cancel_order(self, **kwargs):
        self.cancelled_orders.append(kwargs["order_id"])

    def place_tpsl(self, **kwargs):
        if kwargs["plan_type"] == self.fail_plan_type:
            raise RuntimeError("plan rejected")
        self.plans.append(kwargs)
        order_id = f"p{len(self.plans)}"
        self.pending.add(order_id)
        return order_id

    def pending_tpsl_ids(self, **_):
        return set(self.pending)

    def cancel_plan(self, **kwargs):
        self.cancelled_plans.append(kwargs["order_id"])
        self.pending.discard(kwargs["order_id"])

    def modify_tpsl(self, **kwargs):
        self.modified.append(kwargs)


def london_trade() -> TradeSignal:
    return TradeSignal(
        id=55, symbol="XAUUSDT", timeframe="15m", side="LONG", status="PENDING", bias="session",
        strategy_version="xau_london_bo", signal_time=datetime(2026, 12, 18, 14, 45), entry_price=3690.40,
        stop_loss=3658.18, take_profit=3722.62, risk_reward=1.0, signal_score=0, reason="", setup_json="{}",
        bitget_order_status="PAPER",
    )


def trend_trade() -> TradeSignal:
    return TradeSignal(
        id=7, symbol="XAUUSDT", timeframe="1d", side="LONG", status="OPEN", bias="trend",
        strategy_version="xau_d1_trend", signal_time=datetime(2026, 12, 18, 7, 0), entry_price=3700.0,
        stop_loss=3488.0, take_profit=0.0, risk_reward=0.0, signal_score=0, reason="", setup_json="{}",
        bitget_order_status="PAPER",
    )


def open_london(client: FakeClient) -> TradeSignal:
    trade = london_trade()
    open_leg(client, CONFIG, trade, limit_price=3690.40, risk_per_oz=32.22, now=NOW, times=LONDON_TIMES)
    return trade


def leg_of(trade: TradeSignal) -> LiveLeg:
    return LiveLeg.from_json(trade.bitget_live_json)


class AccountCheckTest(unittest.TestCase):
    def test_fixed_size_is_one_hundredth_of_a_lot(self) -> None:
        self.assertEqual(LIVE_ORDER_SIZE_OZ, 1.0)  # 0.01 lot x 100 oz

    def test_account_must_be_in_hedge_mode(self) -> None:
        with self.assertRaisesRegex(LiveCheckError, "Hedge"):
            check_account(FakeClient(pos_mode="one_way_mode"), CONFIG, "LONG", 3690.4, 3658.18)

    def test_leverage_that_liquidates_before_the_stop_is_refused(self) -> None:
        # Trend stop 5.7% away x 10 = 0.57 >= 0.5
        with self.assertRaisesRegex(LiveCheckError, "x10"):
            check_account(FakeClient(leverage="10"), CONFIG, "LONG", 3700.0, 3488.0)


class LondonLiveTest(unittest.TestCase):
    def test_limit_order_is_sent_with_the_fixed_size(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        order = client.orders[0]
        self.assertEqual(trade.bitget_order_status, LIVE_PENDING)
        self.assertEqual((order["price"], order["size"], order["hold_side"], order["trade_side"]), (3690.40, 1.0, "long", "open"))
        self.assertEqual(order["client_oid"], "xau-55-entry")
        self.assertEqual(client.plans, [])  # protection comes only after the fill

    def test_skipped_account_sends_nothing(self) -> None:
        client = FakeClient(pos_mode="one_way_mode")
        trade = open_london(client)
        self.assertEqual(trade.bitget_order_status, LIVE_SKIPPED)
        self.assertEqual(client.orders, [])

    def test_fill_places_size_bound_stop_and_target(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        message = sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_OPEN)
        self.assertEqual([(p["plan_type"], p["trigger_price"], p["size"]) for p in client.plans],
                         [("loss_plan", 3658.18, 1.0), ("profit_plan", 3722.62, 1.0)])
        self.assertIn("đã khớp 1.00 oz", message)

    def test_partial_fill_cancels_the_rest_and_protects_the_filled_size(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        client.order_states = [
            {"state": "partially_filled", "baseVolume": "0.4", "priceAvg": "3690.4"},
            {"state": "canceled", "baseVolume": "0.4", "priceAvg": "3690.4"},
        ]
        sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        self.assertEqual(client.cancelled_orders, ["o1"])
        self.assertEqual({p["size"] for p in client.plans}, {0.4})

    def test_unfilled_order_waits_then_is_cancelled_after_expiry(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        client.order_states = [{"state": "live", "baseVolume": "0"}]
        self.assertIsNone(sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES))
        self.assertEqual(trade.bitget_order_status, LIVE_PENDING)

        client.order_states = [{"state": "live", "baseVolume": "0"}, {"state": "canceled", "baseVolume": "0"}]
        sync_leg(client, CONFIG, trade, now=LONDON_TIMES.expires_at, times=LONDON_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_CANCELLED)
        self.assertEqual(client.cancelled_orders, ["o1"])

    def test_stop_hit_on_exchange_cancels_the_target(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        client.pending.discard("p1")  # the loss_plan fired
        message = sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_CLOSED)
        self.assertEqual(leg_of(trade).close_reason, "SL")
        self.assertEqual(client.cancelled_plans, ["p2"])
        self.assertIn("chạm SL", message)

    def test_time_exit_closes_only_this_legs_size_then_drops_its_plans(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        sync_leg(client, CONFIG, trade, now=LONDON_TIMES.exit_at, times=LONDON_TIMES)
        close = client.orders[-1]
        self.assertEqual((close["trade_side"], close["size"], close["hold_side"]), ("close", 1.0, "long"))
        self.assertNotIn("price", close)
        self.assertEqual(sorted(client.cancelled_plans), ["p1", "p2"])
        self.assertEqual(leg_of(trade).close_reason, "TIME")

    def test_time_exit_leaves_a_newer_overlapping_leg_protected(self) -> None:
        # Yesterday's leg runs out of time while today's leg on the same side stays open.
        client = FakeClient()
        older, newer = open_london(client), london_trade()
        newer.id = 56
        newer_times = LiveTimes(expires_at=LONDON_TIMES.expires_at, exit_at=LONDON_TIMES.exit_at + timedelta(days=1))
        open_leg(client, CONFIG, newer, limit_price=3690.40, risk_per_oz=32.22, now=NOW, times=newer_times)
        for now in (NOW, LONDON_TIMES.exit_at):
            sync_leg(client, CONFIG, older, now=now, times=LONDON_TIMES)
            sync_leg(client, CONFIG, newer, now=now, times=newer_times)
        self.assertEqual((older.bitget_order_status, newer.bitget_order_status), (LIVE_CLOSED, LIVE_OPEN))
        self.assertEqual([order["size"] for order in client.orders if order["trade_side"] == "close"], [1.0])
        self.assertEqual(client.pending, {leg_of(newer).sl_order_id, leg_of(newer).tp_order_id})

    def test_failed_time_exit_keeps_the_exchange_stop(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        client.fail_close = True
        message = sync_leg(client, CONFIG, trade, now=LONDON_TIMES.exit_at, times=LONDON_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_OPEN)
        self.assertEqual(client.cancelled_plans, [])
        self.assertIn("THẤT BẠI", message)

    def test_failed_protection_closes_the_leg_and_removes_the_placed_stop(self) -> None:
        client = FakeClient()
        trade = open_london(client)
        client.fail_plan_type = "profit_plan"
        message = sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_FAILED)
        self.assertEqual(client.orders[-1]["trade_side"], "close")
        self.assertEqual(client.cancelled_plans, ["p1"])
        self.assertIn("không đặt được SL/TP", message)

    def test_api_error_during_sync_keeps_state(self) -> None:
        client = FakeClient()
        trade = open_london(client)

        def broken(**_):
            raise RuntimeError("timeout")

        client.get_order = broken
        self.assertIsNone(sync_leg(client, CONFIG, trade, now=NOW, times=LONDON_TIMES))
        self.assertEqual(trade.bitget_order_status, LIVE_PENDING)
        self.assertIn("timeout", trade.bitget_error)


class TrendLiveTest(unittest.TestCase):
    def open_trend(self, client: FakeClient) -> TradeSignal:
        trade = trend_trade()
        client.order_states = [{"state": "filled", "baseVolume": "1", "priceAvg": "3701.5"}]
        open_leg(client, CONFIG, trade, limit_price=None, risk_per_oz=212.0, now=NOW, times=TREND_TIMES)
        return trade

    def test_market_entry_is_protected_in_the_same_run_without_target(self) -> None:
        client = FakeClient()
        trade = self.open_trend(client)
        self.assertIsNone(client.orders[0]["price"])  # market order
        self.assertEqual(client.orders[0]["size"], 1.0)
        self.assertEqual(trade.bitget_order_status, LIVE_OPEN)
        self.assertEqual([p["plan_type"] for p in client.plans], ["loss_plan"])

    def test_trailing_stop_follows_the_paper_stop(self) -> None:
        client = FakeClient()
        trade = self.open_trend(client)
        trade.stop_loss = 3550.0
        message = sync_leg(client, CONFIG, trade, now=NOW, times=TREND_TIMES)
        self.assertEqual(client.modified[0]["trigger_price"], 3550.0)
        self.assertEqual(leg_of(trade).stop_price, 3550.0)
        self.assertIn("dời SL", message)
        self.assertIsNone(sync_leg(client, CONFIG, trade, now=NOW, times=TREND_TIMES))  # no repeat

    def test_paper_exit_closes_the_live_leg(self) -> None:
        client = FakeClient()
        trade = self.open_trend(client)
        trade.status = "CLOSED"
        sync_leg(client, CONFIG, trade, now=NOW, times=TREND_TIMES)
        self.assertEqual(trade.bitget_order_status, LIVE_CLOSED)
        self.assertEqual(leg_of(trade).close_reason, "PAPER_STOP")


if __name__ == "__main__":
    unittest.main()
