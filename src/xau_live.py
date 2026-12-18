"""Real Bitget execution for the XAU paper signals (London breakout-retest and D1 trend).

The paper record stays the strategy's source of truth: its R results are untouched. This module
mirrors a signal with real orders and tracks them in `bitget_order_status` + `bitget_live_json`.

Both legs trade the same symbol, so the account must be in hedge mode and every TP/SL is a
size-bound plan (profit_plan / loss_plan): closing one leg never closes the other leg's size.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, replace
from datetime import datetime

import requests

from src.bitget_client import BitgetClient, format_size
from src.models import TradeSignal

logger = logging.getLogger(__name__)

LIVE_PENDING = "LIVE_PENDING"      # entry order sent, not filled yet
LIVE_OPEN = "LIVE_OPEN"            # filled and protected by a stop on the exchange
LIVE_CLOSED = "LIVE_CLOSED"
LIVE_CANCELLED = "LIVE_CANCELLED"  # entry never filled
LIVE_SKIPPED = "LIVE_SKIPPED"      # no order sent (filter, size, account check)
LIVE_FAILED = "LIVE_FAILED"        # an order step failed; see bitget_error
ACTIVE_LIVE_STATUSES = [LIVE_PENDING, LIVE_OPEN]

MIN_SIZE = 0.01  # XAUUSDT minTradeNum, in oz
# Stop distance (fraction of price) x leverage must stay below this, so the stop fires well before liquidation.
MAX_LEVERAGED_STOP = 0.5
BITGET_ERRORS = (requests.RequestException, RuntimeError, ValueError, KeyError)


class LiveCheckError(Exception):
    """The account is not in a state where an order may be sent; nothing was placed."""


@dataclass(frozen=True)
class LiveConfig:
    symbol: str
    product_type: str
    margin_mode: str
    margin_coin: str
    risk_pct: float
    max_size: float


@dataclass(frozen=True)
class LiveLeg:
    hold_side: str                     # long | short
    size: float                        # ordered size, oz
    stop_price: float                  # stop currently on the exchange (or to be placed)
    entry_order_id: str | None = None
    filled_size: float = 0.0
    fill_price: float | None = None
    sl_order_id: str | None = None
    tp_order_id: str | None = None
    close_reason: str | None = None    # SL | TP | TIME | PAPER_STOP

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> LiveLeg:
        return cls(**json.loads(raw))


@dataclass(frozen=True)
class LiveTimes:
    """Exchange-side deadlines of a leg; None when the strategy has none (the D1 trend)."""
    expires_at: datetime | None = None  # unfilled entry is cancelled after this (UTC)
    exit_at: datetime | None = None     # open leg is closed at market after this (UTC)
    follow_paper_close: bool = False    # close the leg when the paper trade closes (D1 trend exits on daily bars)


def hold_side_of(side: str) -> str:
    return "long" if side == "LONG" else "short"


def position_size(equity: float, risk_pct: float, stop_distance: float, max_size: float) -> float:
    """Oz to trade so that hitting the stop loses risk_pct of equity; 0 when below the minimum size."""
    if equity <= 0 or stop_distance <= 0:
        return 0.0
    size = min(equity * risk_pct / 100 / stop_distance, max_size)
    size = float(format_size(size))
    return size if size >= MIN_SIZE else 0.0


def check_account(client: BitgetClient, config: LiveConfig, side: str, entry: float, stop: float) -> float:
    """Return account equity, or raise LiveCheckError when the account cannot take this trade safely."""
    account = client.get_account(symbol=config.symbol, product_type=config.product_type, margin_coin=config.margin_coin)
    if account.get("posMode") != "hedge_mode":
        raise LiveCheckError("tài khoản Bitget chưa bật chế độ Hedge (hai chiều) cho USDT-M Futures")
    if config.margin_mode == "isolated":
        leverage_field = "isolatedLongLever" if side == "LONG" else "isolatedShortLever"
    else:
        leverage_field = "crossedMarginLeverage"
    leverage = float(account.get(leverage_field) or 0)
    if leverage <= 0:
        raise LiveCheckError(f"không đọc được đòn bẩy ({leverage_field})")
    stop_fraction = abs(entry - stop) / entry
    if stop_fraction * leverage >= MAX_LEVERAGED_STOP:
        raise LiveCheckError(
            f"đòn bẩy x{leverage:g} quá cao: SL cách {stop_fraction * 100:.2f}% giá, có thể bị thanh lý trước khi chạm SL"
        )
    return float(account.get("accountEquity") or 0)


def _client_oid(trade: TradeSignal, role: str) -> str:
    # Deterministic ids: a retried run is rejected by Bitget as a duplicate instead of doubling the order.
    return f"xau-{trade.id}-{role}"


def _save(trade: TradeSignal, status: str, leg: LiveLeg | None, error: str | None = None) -> None:
    trade.bitget_order_status = status
    trade.bitget_live_json = leg.to_json() if leg else trade.bitget_live_json
    trade.bitget_error = error


def _label(trade: TradeSignal) -> str:
    return f"[{trade.symbol}] LIVE #{trade.id}"


def open_leg(
    client: BitgetClient,
    config: LiveConfig,
    trade: TradeSignal,
    *,
    limit_price: float | None,
    risk_per_oz: float,
    now: datetime,
    times: LiveTimes,
) -> str:
    """Send the entry order of a new paper signal. Limit at limit_price, or market when None.

    Returns a one-line Telegram note. A market entry is protected in the same call.
    """
    reference_price = limit_price if limit_price is not None else trade.entry_price
    try:
        equity = check_account(client, config, trade.side, reference_price, trade.stop_loss)
    except LiveCheckError as exc:
        _save(trade, LIVE_SKIPPED, None, str(exc))
        return f"LIVE: không vào lệnh thật, {exc}."
    except BITGET_ERRORS as exc:
        logger.warning("XAU live #%s: account check failed: %s", trade.id, exc)
        _save(trade, LIVE_FAILED, None, f"account: {exc}")
        return f"LIVE: lỗi đọc tài khoản Bitget, không vào lệnh ({exc})."

    size = position_size(equity, config.risk_pct, risk_per_oz, config.max_size)
    if size <= 0:
        _save(trade, LIVE_SKIPPED, None, "size below minimum")
        return f"LIVE: khối lượng tính ra nhỏ hơn {MIN_SIZE} oz, không vào lệnh."

    leg = LiveLeg(hold_side=hold_side_of(trade.side), size=size, stop_price=trade.stop_loss)
    try:
        result = client.place_order(
            symbol=config.symbol,
            product_type=config.product_type,
            margin_mode=config.margin_mode,
            margin_coin=config.margin_coin,
            size=size,
            hold_side=leg.hold_side,
            trade_side="open",
            client_oid=_client_oid(trade, "entry"),
            price=limit_price,
        )
    except BITGET_ERRORS as exc:
        logger.warning("XAU live #%s: entry order failed: %s", trade.id, exc)
        _save(trade, LIVE_FAILED, leg, f"entry: {exc}")
        return f"LIVE: đặt lệnh vào thất bại ({exc})."

    leg = replace(leg, entry_order_id=result.order_id)
    _save(trade, LIVE_PENDING, leg)
    risk_usdt = size * risk_per_oz
    order_label = f"Limit {limit_price:.2f}" if limit_price is not None else "Market"
    note = f"LIVE: {order_label} {size:.2f} oz, rủi ro ~${risk_usdt:.2f} ({risk_usdt / equity * 100:.2f}% vốn)."
    if limit_price is None:
        follow_up = sync_leg(client, config, trade, now=now, times=times)
        if follow_up:
            note += "\n" + follow_up
    return note


def sync_leg(client: BitgetClient, config: LiveConfig, trade: TradeSignal, *, now: datetime, times: LiveTimes) -> str | None:
    """Bring one live leg one step forward; returns a Telegram message when something changed."""
    if not trade.bitget_live_json:
        return None
    leg = LiveLeg.from_json(trade.bitget_live_json)
    try:
        if trade.bitget_order_status == LIVE_PENDING:
            return _sync_pending(client, config, trade, leg, now, times)
        if trade.bitget_order_status == LIVE_OPEN:
            return _sync_open(client, config, trade, leg, now, times)
    except BITGET_ERRORS as exc:
        # Transient API errors leave the state as is; the exchange-side stop keeps protecting the leg.
        logger.warning("XAU live #%s: sync failed: %s", trade.id, exc)
        trade.bitget_error = f"sync: {exc}"
    return None


def _sync_pending(
    client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg, now: datetime, times: LiveTimes
) -> str | None:
    order = client.get_order(symbol=config.symbol, product_type=config.product_type, order_id=leg.entry_order_id)
    state = order.get("state")
    filled = float(order.get("baseVolume") or 0)
    expired = times.expires_at is not None and now >= times.expires_at
    if state in {"live", "partially_filled"} and (expired or filled > 0):
        # Expired, or partly filled: stop further fills so the protected size is final.
        try:
            client.cancel_order(
                symbol=config.symbol, product_type=config.product_type, margin_coin=config.margin_coin,
                order_id=leg.entry_order_id,
            )
        except BITGET_ERRORS as exc:
            logger.info("XAU live #%s: cancel raced with a fill: %s", trade.id, exc)
        order = client.get_order(symbol=config.symbol, product_type=config.product_type, order_id=leg.entry_order_id)
        state = order.get("state")
        filled = float(order.get("baseVolume") or 0)
    if state in {"live", "partially_filled"} and filled <= 0:
        return None  # still waiting for the retest
    if filled <= 0:
        _save(trade, LIVE_CANCELLED, leg)
        return f"{_label(trade)}: huỷ lệnh chờ trên Bitget, giá không về {trade.entry_price:.2f}."

    leg = replace(leg, filled_size=filled, fill_price=float(order.get("priceAvg") or trade.entry_price))
    return _protect(client, config, trade, leg)


def _protect(client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg) -> str:
    """Place the size-bound SL (and TP when the strategy has one); close the leg if that fails."""
    common = dict(
        symbol=config.symbol, product_type=config.product_type, margin_coin=config.margin_coin,
        hold_side=leg.hold_side, size=leg.filled_size,
    )
    try:
        leg = replace(leg, sl_order_id=_place_plan(client, trade, "loss_plan", leg.stop_price, "sl", common))
        if trade.take_profit > 0:
            leg = replace(leg, tp_order_id=_place_plan(client, trade, "profit_plan", trade.take_profit, "tp", common))
    except BITGET_ERRORS as exc:
        logger.error("XAU live #%s: protection failed, closing the leg: %s", trade.id, exc)
        closed = _close_at_market(client, config, trade, leg, "PROTECT_FAILED")
        if closed.close_reason != "PROTECT_FAILED":
            _save(trade, LIVE_FAILED, leg, f"protect: {exc}; close failed")
            return f"{_label(trade)}: ⚠️ không đặt được SL/TP và ĐÓNG LỆNH THẤT BẠI. Vào Bitget xử lý ngay!"
        _cancel_plans(client, config, trade, leg, {i for i in (leg.sl_order_id, leg.tp_order_id) if i})
        _save(trade, LIVE_FAILED, closed, f"protect: {exc}")
        return f"{_label(trade)}: ⚠️ không đặt được SL/TP ({exc}), đã đóng {leg.filled_size:.2f} oz."

    _save(trade, LIVE_OPEN, leg)
    targets = f"SL {leg.stop_price:.2f}" + (f" | TP {trade.take_profit:.2f}" if trade.take_profit > 0 else "")
    return f"{_label(trade)}: đã khớp {leg.filled_size:.2f} oz giá {leg.fill_price:.2f}, đã đặt {targets} trên sàn."


def _place_plan(client: BitgetClient, trade: TradeSignal, plan_type: str, price: float, role: str, common: dict) -> str:
    order_id = client.place_tpsl(plan_type=plan_type, trigger_price=price, client_oid=_client_oid(trade, role), **common)
    if not order_id:
        # Without an id the plan cannot be tracked, and a missing id would later read as "triggered".
        raise ValueError(f"Bitget returned no orderId for {plan_type}")
    return str(order_id)


def _sync_open(
    client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg, now: datetime, times: LiveTimes
) -> str | None:
    pending = client.pending_tpsl_ids(symbol=config.symbol, product_type=config.product_type)
    sl_gone = leg.sl_order_id not in pending
    tp_gone = leg.tp_order_id is not None and leg.tp_order_id not in pending
    if sl_gone or tp_gone:
        # One plan fired and closed the leg: the other one must go, or it would later hit the other leg.
        reason = "SL" if sl_gone else "TP"
        _cancel_plans(client, config, trade, leg, pending)
        leg = replace(leg, close_reason=reason)
        _save(trade, LIVE_CLOSED, leg)
        price = leg.stop_price if reason == "SL" else trade.take_profit
        return f"{_label(trade)}: Bitget đã đóng {leg.filled_size:.2f} oz do chạm {reason} (~{price:.2f})."

    if times.exit_at is not None and now >= times.exit_at:
        return _close_and_report(client, config, trade, leg, pending, "TIME", "đóng cuối phiên")
    if times.follow_paper_close and trade.status == "CLOSED":
        # The paper trend stop fired on the daily bar while the exchange stop did not: follow the paper exit.
        return _close_and_report(client, config, trade, leg, pending, "PAPER_STOP", "đóng theo tín hiệu thoát D1")

    if trade.stop_loss != leg.stop_price:
        client.modify_tpsl(
            symbol=config.symbol, product_type=config.product_type, margin_coin=config.margin_coin,
            order_id=leg.sl_order_id, trigger_price=trade.stop_loss, size=leg.filled_size,
        )
        previous = leg.stop_price
        _save(trade, LIVE_OPEN, replace(leg, stop_price=trade.stop_loss))
        return f"{_label(trade)}: đã dời SL trên Bitget {previous:.2f} -> {trade.stop_loss:.2f}."
    return None


def _close_and_report(
    client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg, pending: set[str], reason: str, text: str
) -> str:
    # Close first: if the market order fails, the SL/TP plans still protect the leg and the next run retries.
    closed = _close_at_market(client, config, trade, leg, reason)
    if closed.close_reason != reason:
        _save(trade, LIVE_OPEN, leg, "market close failed")
        return f"{_label(trade)}: ⚠️ {text} THẤT BẠI, lệnh {leg.filled_size:.2f} oz vẫn mở (SL/TP vẫn trên sàn), bot sẽ thử lại."
    _cancel_plans(client, config, trade, leg, pending)
    _save(trade, LIVE_CLOSED, closed)
    return f"{_label(trade)}: {text}, đã đóng {leg.filled_size:.2f} oz theo giá thị trường."


def _cancel_plans(client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg, pending: set[str]) -> None:
    for order_id, plan_type in ((leg.sl_order_id, "loss_plan"), (leg.tp_order_id, "profit_plan")):
        if order_id is None or order_id not in pending:
            continue
        try:
            client.cancel_plan(
                symbol=config.symbol, product_type=config.product_type, margin_coin=config.margin_coin,
                order_id=order_id, plan_type=plan_type,
            )
        except BITGET_ERRORS as exc:
            logger.warning("XAU live #%s: cancel %s %s failed: %s", trade.id, plan_type, order_id, exc)


def _close_at_market(client: BitgetClient, config: LiveConfig, trade: TradeSignal, leg: LiveLeg, reason: str) -> LiveLeg:
    """Reduce the hedge side by this leg's size only; close_reason is set only when the order was accepted."""
    try:
        client.place_order(
            symbol=config.symbol, product_type=config.product_type, margin_mode=config.margin_mode,
            margin_coin=config.margin_coin, size=leg.filled_size, hold_side=leg.hold_side, trade_side="close",
            client_oid=_client_oid(trade, f"close-{reason.lower()}"),
        )
    except BITGET_ERRORS as exc:
        logger.error("XAU live #%s: market close failed: %s", trade.id, exc)
        return leg
    return replace(leg, close_reason=reason)
