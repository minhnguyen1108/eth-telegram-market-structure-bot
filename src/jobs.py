from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from src.ai_trade_analyzer import analyze_trade_with_ai, format_ai_trade_review_message
from src.bitget_client import BitgetClient, fetch_bitget_candles
from src.binance_client import Candle, fetch_klines
from src.config import settings
from src.models import AiTradeReview, DailySummary, StrategyInsight, TradeSignal
from src.strategy import build_signal
from src.storage import get_storage
from src.telegram_client import send_telegram_message
from src.time_utils import utc_to_local_naive
from src.xau_session_strategy import STRATEGY_VERSION as XAU_STRATEGY_VERSION
from src.xau_session_strategy import TIMEFRAME as XAU_TIMEFRAME
from src.xau_session_strategy import XauSessionParams, XauSetup, find_setup, replay_setup, with_atr_stop
from src.xau_trend_strategy import STRATEGY_VERSION as XAU_TREND_VERSION
from src.xau_trend_strategy import TIMEFRAME as XAU_TREND_TIMEFRAME
from src.xau_trend_strategy import DailyBar, TrendParams, TrendPosition, atr_before, daily_bars
from src.xau_trend_strategy import advance as advance_trend
from src.xau_trend_strategy import find_entry as find_trend_entry
from src.xau_live import ACTIVE_LIVE_STATUSES, LIVE_ORDER_SIZE_OZ, LiveConfig, LiveTimes, open_leg, sync_leg

logger = logging.getLogger(__name__)
SIDE_LABELS = {"LONG": "MUA", "SHORT": "BÁN"}
# Paper strategies are evaluated on Bitget data and reported apart from the live bot.
PAPER_STRATEGIES = {XAU_STRATEGY_VERSION, XAU_TREND_VERSION}
MAX_TREND_SIGNAL_AGE = timedelta(days=4)  # covers a weekend; older last bars mean the feed is stale
MAX_LIVE_TREND_DELAY = timedelta(hours=24)  # a real market entry long after the daily close is a different trade


def init_storage():
    storage = get_storage()
    storage.init()
    return storage


def normalize_strategy_version(strategy_version: str | None) -> str:
    if strategy_version in {"v1", "v1_intraday", None, ""}:
        return "intraday"
    if strategy_version == "v1_swing":
        return "swing"
    return strategy_version


def format_signal_message(signal: TradeSignal) -> str:
    side_label = {"LONG": "MUA", "SHORT": "BÁN"}.get(signal.side, signal.side)
    bias_label = {"bullish": "Tăng", "bearish": "Giảm", "neutral": "Trung lập"}.get(signal.bias, signal.bias)
    strategy_version = normalize_strategy_version(signal.strategy_version)
    message = (
        f"[{signal.symbol}] Tín hiệu {side_label}\n"
        f"Xu hướng chính: {bias_label}\n"
        f"Khung vào lệnh: {signal.timeframe}\n"
        f"Loại setup: {strategy_version}\n"
        f"Điểm vào lệnh: {signal.entry_price:.2f}\n"
        f"SL: {signal.stop_loss:.2f}\n"
        f"TP: {signal.take_profit:.2f}\n"
        f"RR: {signal.risk_reward:.2f}\n"
        f"Điểm chất lượng: {signal.signal_score}\n"
        f"Lý do: {signal.reason}"
    )
    if signal.bitget_order_status:
        message += f"\nBitget: {signal.bitget_order_status}"
        if signal.bitget_order_id:
            message += f" | Order ID: {signal.bitget_order_id}"
        if signal.bitget_error:
            message += f" | Lỗi: {signal.bitget_error[:180]}"
    return message


def execute_bitget_order(signal: TradeSignal) -> None:
    if not settings.bitget_trading_enabled:
        signal.bitget_order_status = "DISABLED"
        return

    if not settings.bitget_api_key or not settings.bitget_api_secret or not settings.bitget_api_passphrase:
        signal.bitget_order_status = "SKIPPED"
        signal.bitget_error = "Thiếu BITGET_API_KEY, BITGET_API_SECRET hoặc BITGET_API_PASSPHRASE."
        return

    order_size = settings.bitget_order_size(signal.symbol)
    if not order_size:
        signal.bitget_order_status = "SKIPPED"
        signal.bitget_error = f"Thiếu BITGET_ORDER_SIZE_{signal.symbol} hoặc BITGET_DEFAULT_ORDER_SIZE."
        return

    client = BitgetClient(
        api_key=settings.bitget_api_key,
        api_secret=settings.bitget_api_secret,
        passphrase=settings.bitget_api_passphrase,
        base_url=settings.bitget_base_url,
    )
    try:
        bitget_symbol = settings.bitget_symbol(signal.symbol)
        leverage = settings.bitget_leverage(signal.symbol)
        if leverage:
            client.set_leverage(
                symbol=bitget_symbol,
                product_type=settings.bitget_product_type,
                margin_coin=settings.bitget_margin_coin,
                leverage=leverage,
            )
        result = client.place_market_order(
            symbol=bitget_symbol,
            side=signal.side,
            size=order_size,
            product_type=settings.bitget_product_type,
            margin_mode=settings.bitget_margin_mode,
            margin_coin=settings.bitget_margin_coin,
            take_profit=signal.take_profit,
            stop_loss=signal.stop_loss,
            client_oid_prefix=f"trade-{signal.id}",
        )
    except Exception as exc:
        signal.bitget_order_status = "FAILED"
        signal.bitget_error = str(exc)
        return

    signal.bitget_order_id = result.order_id
    signal.bitget_client_oid = result.client_oid
    signal.bitget_order_status = "PLACED"
    signal.bitget_error = None


def signal_scan_configs() -> list[dict[str, str | float | int]]:
    configs: list[dict[str, str | float | int]] = [
        {
            "label": "intraday",
            "timeframe": settings.timeframe,
            "higher_timeframe": settings.higher_timeframe,
            "risk_reward": settings.risk_reward,
            "min_signal_score": settings.min_signal_score,
            "strategy_version": "intraday",
        }
    ]
    if settings.swing_enabled:
        configs.append(
            {
                "label": "swing",
                "timeframe": settings.swing_timeframe,
                "higher_timeframe": settings.swing_higher_timeframe,
                "risk_reward": settings.swing_risk_reward,
                "min_signal_score": settings.swing_min_signal_score,
                "strategy_version": "swing",
            }
        )
    return configs


def strategy_min_score(strategy_version: str) -> int:
    if normalize_strategy_version(strategy_version) == "swing":
        return settings.swing_min_signal_score
    return settings.min_signal_score


def is_weekend_trade(trigger_time: datetime) -> bool:
    return trigger_time.weekday() >= 5


def xau_params() -> XauSessionParams:
    return XauSessionParams(rr=settings.xau_session_rr)


def fetch_xau_candles(limit: int) -> list[Candle]:
    # Bitget perp candles: the backtest used this exact feed (Binance has no XAU market).
    return fetch_bitget_candles(
        settings.bitget_symbol(settings.xau_session_symbol),
        XAU_TIMEFRAME,
        limit=limit,
        base_url=settings.bitget_base_url,
        product_type=settings.bitget_product_type,
    )


def fetch_xau_daily_bars() -> list[DailyBar]:
    # 4H candles align with UTC days; the public endpoint returns roughly the last 90 days.
    candles = fetch_bitget_candles(
        settings.bitget_symbol(settings.xau_session_symbol),
        "4H",
        limit=1000,
        base_url=settings.bitget_base_url,
        product_type=settings.bitget_product_type,
    )
    return daily_bars(candles)


def load_xau_daily_bars() -> list[DailyBar]:
    """Daily bars, or [] when Bitget is unavailable, so one failed request never blocks the other jobs."""
    try:
        return fetch_xau_daily_bars()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        logger.warning("XAU daily bars unavailable: %s", exc)
        return []


def format_atr_tag(atr_pct: float | None) -> str:
    threshold = settings.xau_session_min_atr_pct
    if atr_pct is None:
        return "Lọc ATR: không có dữ liệu"
    if atr_pct >= threshold:
        return f"Lọc ATR: {atr_pct:.2f}% >= {threshold:.2f}% -> ĐẠT"
    return f"Lọc ATR: {atr_pct:.2f}% < {threshold:.2f}% -> BIẾN ĐỘNG THẤP, chỉ theo dõi"


def live_credentials_configured() -> bool:
    return bool(settings.bitget_api_key and settings.bitget_api_secret and settings.bitget_api_passphrase)


def xau_live_client() -> BitgetClient:
    return BitgetClient(
        api_key=settings.bitget_api_key,
        api_secret=settings.bitget_api_secret,
        passphrase=settings.bitget_api_passphrase,
        base_url=settings.bitget_base_url,
    )


def xau_live_config() -> LiveConfig:
    return LiveConfig(
        symbol=settings.bitget_symbol(settings.xau_session_symbol),
        product_type=settings.bitget_product_type,
        margin_mode=settings.bitget_margin_mode,
        margin_coin=settings.bitget_margin_coin,
        size=LIVE_ORDER_SIZE_OZ,
    )


def xau_live_times(trade: TradeSignal) -> LiveTimes:
    if trade.strategy_version == XAU_TREND_VERSION:
        return LiveTimes(follow_paper_close=True)
    setup = XauSetup.from_json(trade.setup_json)
    return LiveTimes(expires_at=setup.expires_at, exit_at=setup.exit_at)


def start_xau_live(signal: TradeSignal, *, limit_price: float | None, risk_per_oz: float, now: datetime) -> str | None:
    """Mirror a new paper signal with a real order; Bitget credentials are the only on/off switch."""
    if not live_credentials_configured():
        return None
    return open_leg(
        xau_live_client(),
        xau_live_config(),
        signal,
        limit_price=limit_price,
        risk_per_oz=risk_per_oz,
        now=now,
        times=xau_live_times(signal),
    )


def sync_xau_live(storage, now: datetime | None = None) -> None:
    """Advance every live XAU leg (fills, SL/TP, time exit, trailing stop) and alert on changes.

    Runs whenever credentials exist, the same condition that opens live legs.
    """
    if not live_credentials_configured():
        return
    trades = storage.list_live_trades(ACTIVE_LIVE_STATUSES)
    if not trades:
        return
    now = now or datetime.now(UTC)
    client, config = xau_live_client(), xau_live_config()
    for trade in trades:
        message = sync_leg(client, config, trade, now=now, times=xau_live_times(trade))
        storage.update_trade_signal(trade)
        if message:
            send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)


def format_xau_pending_message(signal: TradeSignal, setup: XauSetup) -> str:
    stop_basis = " (biên đối diện, thiếu ATR)" if setup.atr_pct is None else f" ({xau_params().stop_atr_mult:g} x ATR ngày)"
    return (
        f"[{signal.symbol}] PAPER - Lệnh chờ {SIDE_LABELS.get(signal.side, signal.side)} (London breakout-retest)\n"
        f"Vùng phiên Á: {setup.range_low:.2f} - {setup.range_high:.2f}\n"
        f"Limit: {signal.entry_price:.2f}\n"
        f"SL: {signal.stop_loss:.2f}{stop_basis}\n"
        f"TP: {signal.take_profit:.2f}\n"
        f"RR: {signal.risk_reward:.2f}\n"
        f"Rủi ro mỗi 0.01 lot (1 oz): ${abs(signal.entry_price - signal.stop_loss):.2f}\n"
        f"{format_atr_tag(setup.atr_pct)}\n"
        f"Hiệu lực đến: {utc_to_local_naive(setup.expires_at):%H:%M} | "
        f"Đóng bắt buộc: {utc_to_local_naive(setup.exit_at):%H:%M %d/%m}\n"
        f"Lý do: {signal.reason}"
    )


def scan_xau_session(storage, now: datetime | None = None, bars: list[DailyBar] | None = None) -> list[int]:
    """Records and announces the setup; with Bitget credentials a real limit order mirrors it (ATR filter passed)."""
    now = now or datetime.now(UTC)
    params = xau_params()
    setup = find_setup(fetch_xau_candles(limit=200), now, params)
    if setup is None:
        return []
    if now >= setup.expires_at:
        # A late scan (missed cron) must not announce a limit order that can no longer be placed.
        logger.warning("XAU London setup found after its expiry (%s), not announced.", setup.expires_at)
        return []
    symbol = settings.xau_session_symbol
    trigger_time = utc_to_local_naive(setup.signal_close_time)
    # The first breakout of the day is deterministic, so later scans hit the same side + candle time.
    if storage.latest_duplicate(symbol, setup.side, trigger_time, XAU_TIMEFRAME):
        return []

    bars = load_xau_daily_bars() if bars is None else bars
    atr_values = atr_before(bars, setup.signal_close_time.date())
    atr_pct = None
    if atr_values is None:
        # Paper only in this case: live orders need the ATR filter, so the fallback stop never reaches Bitget.
        logger.warning("XAU London: no daily ATR, the paper stop falls back to the opposite range edge.")
    else:
        atr, atr_pct = atr_values
        setup = replace(with_atr_stop(setup, atr, params), atr_pct=round(atr_pct, 3))
    risk = abs(setup.entry_price - setup.stop_loss)
    signal = storage.create_trade_signal(
        TradeSignal(
            symbol=symbol,
            timeframe=XAU_TIMEFRAME,
            side=setup.side,
            status="PENDING",
            bias="session",
            strategy_version=XAU_STRATEGY_VERSION,
            signal_time=trigger_time,
            entry_price=setup.entry_price,
            stop_loss=setup.stop_loss,
            take_profit=setup.take_profit,
            risk_reward=round(abs(setup.take_profit - setup.entry_price) / risk, 2),
            signal_score=0,
            reason="Nến M15 đóng ngoài vùng phiên Á trong giờ mở London, chờ giá retest cạnh vừa phá.",
            setup_json=setup.to_json(),
            bitget_order_status="PAPER",
        )
    )
    message = format_xau_pending_message(signal, setup)
    if atr_pct is not None and atr_pct >= settings.xau_session_min_atr_pct:
        live_note = start_xau_live(
            signal, limit_price=setup.entry_price, risk_per_oz=risk, now=now
        )
    else:
        # Low-volatility days lost money in every backtest year: tracked on paper only.
        live_note = "LIVE: bỏ qua, biến động thấp." if live_credentials_configured() else None
    if live_note:
        message += "\n" + live_note
    send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)
    signal.telegram_sent = True
    storage.update_trade_signal(signal)
    return [signal.id]


def xau_trend_params() -> TrendParams:
    return TrendParams(lookback=settings.xau_trend_lookback, atr_mult=settings.xau_trend_atr_mult)


def end_of_utc_day(day: date) -> datetime:
    """Local naive time of the daily close (00:00 UTC of the next day)."""
    return utc_to_local_naive(datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1))


def format_xau_trend_entry_message(signal: TradeSignal, position: TrendPosition) -> str:
    params = xau_trend_params()
    return (
        f"[{signal.symbol}] PAPER - Xu hướng D1: {SIDE_LABELS.get(signal.side, signal.side)} "
        f"tại giá đóng ngày {position.signal_day:%d/%m}\n"
        f"Entry: {signal.entry_price:.2f}\n"
        f"SL ban đầu: {signal.stop_loss:.2f} ({params.atr_mult:g} x ATR{params.atr_period} = {position.initial_risk:.2f})\n"
        f"Không đặt TP: SL dời lên theo giá đóng ngày - {params.atr_mult:g} x ATR\n"
        f"Rủi ro mỗi 0.01 lot (1 oz): ${position.initial_risk:.2f}\n"
        f"Lý do: {signal.reason}"
    )


def scan_xau_trend(storage, now: datetime | None = None, bars: list[DailyBar] | None = None) -> list[int]:
    """One LONG D1 trend position at a time, entered at the last daily close; mirrored live when enabled."""
    now = now or datetime.now(UTC)
    if any(trade.strategy_version == XAU_TREND_VERSION for trade in storage.list_open_trades()):
        return []
    bars = load_xau_daily_bars() if bars is None else bars
    params = xau_trend_params()
    position = find_trend_entry(bars, params)
    if position is None:
        return []
    if now.date() - position.signal_day > MAX_TREND_SIGNAL_AGE:
        logger.warning("XAU trend: last daily bar %s is stale, entry skipped.", position.signal_day)
        return []
    symbol = settings.xau_session_symbol
    signal_time = end_of_utc_day(position.signal_day)
    if storage.latest_duplicate(symbol, position.side, signal_time, XAU_TREND_TIMEFRAME):
        return []

    signal = storage.create_trade_signal(
        TradeSignal(
            symbol=symbol,
            timeframe=XAU_TREND_TIMEFRAME,
            side=position.side,
            status="OPEN",
            bias="trend",
            strategy_version=XAU_TREND_VERSION,
            signal_time=signal_time,
            entry_price=position.entry_price,
            stop_loss=position.stop_loss,
            take_profit=0.0,  # no take profit: exits only on the trailing stop
            risk_reward=0.0,
            signal_score=0,
            reason=f"Giá đóng D1 vượt đỉnh {params.lookback} phiên trước.",
            setup_json=position.to_json(),
            bitget_order_status="PAPER",
        )
    )
    message = format_xau_trend_entry_message(signal, position)
    signal_close = datetime(position.signal_day.year, position.signal_day.month, position.signal_day.day, tzinfo=UTC)
    if now - (signal_close + timedelta(days=1)) > MAX_LIVE_TREND_DELAY:
        live_note = "LIVE: bỏ qua, tín hiệu đã quá 24 giờ sau giá đóng ngày." if live_credentials_configured() else None
    else:
        live_note = start_xau_live(signal, limit_price=None, risk_per_oz=position.initial_risk, now=now)
    if live_note:
        message += "\n" + live_note
    send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)
    signal.telegram_sent = True
    storage.update_trade_signal(signal)
    return [signal.id]


def run_signal_scan() -> str:
    storage = init_storage()
    created_signals: list[int] = []
    for symbol in settings.symbols:
        for config in signal_scan_configs():
            timeframe = str(config["timeframe"])
            higher_timeframe = str(config["higher_timeframe"])
            higher_tf = fetch_klines(symbol, higher_timeframe, limit=220)
            lower_tf = fetch_klines(symbol, timeframe, limit=300)
            setup = build_signal(
                lower_tf=lower_tf,
                higher_tf=higher_tf,
                risk_reward=float(config["risk_reward"]),
                min_signal_score=int(config["min_signal_score"]),
                execution_timeframe=timeframe,
                higher_timeframe=higher_timeframe,
                strategy_version=str(config["strategy_version"]),
            )
            if setup is None:
                continue

            trigger_time = utc_to_local_naive(datetime.fromisoformat(setup.trigger_candle_time))
            if is_weekend_trade(trigger_time):
                continue
            if storage.open_trade_count(symbol, timeframe) >= settings.max_open_trades_per_timeframe:
                continue
            if storage.latest_duplicate(symbol, setup.side, trigger_time, timeframe):
                continue

            signal = TradeSignal(
                symbol=symbol,
                timeframe=timeframe,
                side=setup.side,
                status="OPEN",
                bias=setup.bias,
                strategy_version=setup.strategy_version,
                signal_time=trigger_time,
                entry_price=setup.entry_price,
                stop_loss=setup.stop_loss,
                take_profit=setup.take_profit,
                risk_reward=setup.risk_reward,
                signal_score=setup.signal_score,
                reason=setup.reason,
                setup_json=setup.to_json(),
            )
            signal = storage.create_trade_signal(signal)

            execute_bitget_order(signal)
            signal = storage.update_trade_signal(signal)

            send_telegram_message(
                settings.telegram_bot_token,
                settings.telegram_chat_id,
                format_signal_message(signal),
            )
            signal.telegram_sent = True
            storage.update_trade_signal(signal)
            created_signals.append(signal.id)

    if settings.xau_session_enabled or settings.xau_trend_enabled:
        bars = load_xau_daily_bars()  # one request shared by the ATR tag and the trend scan
        if settings.xau_session_enabled:
            created_signals.extend(scan_xau_session(storage, bars=bars))
        if settings.xau_trend_enabled:
            created_signals.extend(scan_xau_trend(storage, bars=bars))
    sync_xau_live(storage)  # second check per 15 min: a fresh fill gets its SL/TP sooner

    if not created_signals:
        return "No trade setup found."
    return f"Created signals: {', '.join(str(signal_id) for signal_id in created_signals)}."


def resolve_trade_with_candles(trade: TradeSignal, candles: list[Candle]) -> tuple[str, float, datetime] | None:
    for candle in candles:
        candle_open_time = utc_to_local_naive(candle.open_time)
        if candle_open_time <= trade.signal_time:
            continue
        candle_close_time = utc_to_local_naive(candle.close_time)
        if trade.side == "LONG":
            hit_sl = candle.low <= trade.stop_loss
            hit_tp = candle.high >= trade.take_profit
            if hit_sl and hit_tp:
                return "LOSS", trade.stop_loss, candle_close_time
            if hit_sl:
                return "LOSS", trade.stop_loss, candle_close_time
            if hit_tp:
                return "WIN", trade.take_profit, candle_close_time
        else:
            hit_sl = candle.high >= trade.stop_loss
            hit_tp = candle.low <= trade.take_profit
            if hit_sl and hit_tp:
                return "LOSS", trade.stop_loss, candle_close_time
            if hit_sl:
                return "LOSS", trade.stop_loss, candle_close_time
            if hit_tp:
                return "WIN", trade.take_profit, candle_close_time
    return None


def build_recommendation(closed_trades: list[TradeSignal], winrate: float) -> str:
    if not closed_trades:
        return "Chưa có đủ dữ liệu để đưa ra đề xuất."

    if normalize_strategy_version(closed_trades[0].strategy_version) == XAU_STRATEGY_VERSION:
        return "Paper mode: tiếp tục thu thập dữ liệu. Mốc backtest sau phí (lọc ATR): 6 năm WR ~62%, +0.06R/lệnh; 1 năm gần nhất WR ~67%, +0.22R/lệnh."
    if normalize_strategy_version(closed_trades[0].strategy_version) == XAU_TREND_VERSION:
        return "Paper mode: chỉ LONG, ít lệnh (~4-6/năm), winrate ~45-55%, lợi nhuận đến từ vài lệnh chạy dài."

    score_threshold = strategy_min_score(closed_trades[0].strategy_version)
    by_side = Counter(trade.side for trade in closed_trades if trade.outcome == "LOSS")
    by_score = Counter(
        "low_score" if trade.signal_score <= score_threshold else "high_score"
        for trade in closed_trades
        if trade.outcome == "LOSS"
    )
    recommendations: list[str] = []

    if winrate < settings.winrate_alert_threshold:
        recommendations.append("Winrate đang dưới ngưỡng, nên lọc chặt hơn các lệnh có điểm thấp.")
        if by_score["low_score"] >= by_score["high_score"]:
            recommendations.append(f"Tăng MIN_SIGNAL_SCORE lên {score_threshold + 1} để loại bớt các setup yếu.")
        if by_side["LONG"] > by_side["SHORT"]:
            recommendations.append("Lệnh LONG đang thua nhiều hơn, nên ưu tiên giao dịch khi xu hướng giảm thật rõ.")
        elif by_side["SHORT"] > by_side["LONG"]:
            recommendations.append("Lệnh SHORT đang thua nhiều hơn, nên ưu tiên giao dịch khi xu hướng tăng thật rõ.")
        recommendations.append("Có thể thêm bộ lọc ATR hoặc chỉ giao dịch khi volume cao hơn trung bình 20 nến.")
    else:
        recommendations.append("Winrate đang ổn. Tạm thời giữ nguyên logic và tiếp tục thu thập thêm dữ liệu.")

    return " ".join(recommendations)


def recent_eth_closed_history(trade: TradeSignal, all_closed_trades: list[TradeSignal]) -> list[TradeSignal]:
    if trade.symbol.upper() != "ETHUSDT":
        return []

    by_id = {
        candidate.id: candidate
        for candidate in all_closed_trades
        if candidate.id is not None and candidate.symbol.upper() == "ETHUSDT" and candidate.status == "CLOSED"
    }
    if trade.id is not None:
        by_id[trade.id] = trade

    return sorted(
        by_id.values(),
        key=lambda item: item.close_time or datetime.min,
        reverse=True,
    )[: settings.ai_analysis_lookback]


def maybe_send_ai_trade_reviews(
    storage,
    recently_closed: list[TradeSignal],
    all_closed_trades: list[TradeSignal],
    analyzer=analyze_trade_with_ai,
    sender=send_telegram_message,
) -> list[AiTradeReview]:
    if not settings.ai_trade_analysis_enabled or not settings.openai_api_key:
        return []

    reviews: list[AiTradeReview] = []
    for trade in recently_closed:
        history = recent_eth_closed_history(trade, all_closed_trades)
        if len(history) < settings.ai_min_closed_trades:
            continue
        try:
            review = analyzer(trade, history)
            review = storage.upsert_ai_trade_review(review)
            sender(
                settings.telegram_bot_token,
                settings.telegram_chat_id,
                format_ai_trade_review_message(review, trade),
            )
            reviews.append(review)
        except Exception:
            continue
    return reviews


def format_closed_trade_detail(trade: TradeSignal) -> str:
    strategy_version = normalize_strategy_version(trade.strategy_version)
    side_label = {"LONG": "MUA", "SHORT": "BÁN"}.get(trade.side, trade.side)
    outcome_label = {"WIN": "THẮNG", "LOSS": "THUA"}.get(trade.outcome or "", trade.outcome or "CHƯA RÕ")
    if strategy_version == XAU_TREND_VERSION:
        close_reason = "Chạm trailing stop"
    elif trade.close_price is not None and trade.close_price == trade.take_profit:
        close_reason = "Chạm TP"
    elif trade.close_price is not None and trade.close_price == trade.stop_loss:
        close_reason = "Chạm SL"
    else:
        close_reason = "Hết giờ giữ lệnh"
    close_time = trade.close_time.strftime("%Y-%m-%d %H:%M") if trade.close_time else "Không rõ"
    close_price = trade.close_price if trade.close_price is not None else 0.0
    pnl_r = trade.pnl_r if trade.pnl_r is not None else 0.0
    targets = (
        f"SL cuối: {trade.stop_loss:.2f}"
        if strategy_version == XAU_TREND_VERSION
        else f"SL: {trade.stop_loss:.2f} | TP: {trade.take_profit:.2f}"
    )
    return (
        f"#{trade.id} {strategy_version} {trade.timeframe} {side_label}: {outcome_label} ({close_reason})\n"
        f"Thời gian đóng: {close_time}\n"
        f"Entry: {trade.entry_price:.2f} | Giá đóng: {close_price:.2f} | PnL: {pnl_r:+.2f}R\n"
        f"{targets}"
    )


def _run_trade_evaluation_sql_legacy() -> str:
    init_db()
    with SessionLocal() as session:
        open_trades = session.execute(select(TradeSignal).where(TradeSignal.status == "OPEN")).scalars().all()
        candles_by_timeframe: dict[tuple[str, str], list[Candle]] = {}
        closed_now = 0
        for trade in open_trades:
            candle_key = (trade.symbol, trade.timeframe)
            if candle_key not in candles_by_timeframe:
                candles_by_timeframe[candle_key] = fetch_klines(trade.symbol, trade.timeframe, limit=500)
            result = resolve_trade_with_candles(trade, candles_by_timeframe[candle_key])
            if result is None:
                continue
            outcome, close_price, close_time = result
            trade.status = "CLOSED"
            trade.outcome = outcome
            trade.close_price = close_price
            trade.close_time = close_time
            trade.pnl_r = trade.risk_reward if outcome == "WIN" else -1.0
            trade.strategy_version = normalize_strategy_version(trade.strategy_version)
            closed_now += 1

        session.commit()

        all_closed_trades = session.execute(
            select(TradeSignal).where(TradeSignal.status == "CLOSED")
        ).scalars().all()
        if not all_closed_trades:
            return "No closed trades available yet."

        recently_closed = [trade for trade in open_trades if trade.status == "CLOSED"]
        strategy_summaries: dict[str, tuple[float, int, str]] = {}
        for trade in recently_closed:
            closed_trades = [
                candidate
                for candidate in sorted(
                    all_closed_trades,
                    key=lambda item: item.close_time or datetime.min,
                    reverse=True,
                )
                if normalize_strategy_version(candidate.strategy_version) == normalize_strategy_version(trade.strategy_version)
            ][:30]
            wins = sum(1 for candidate in closed_trades if candidate.outcome == "WIN")
            winrate = round((wins / len(closed_trades)) * 100, 2)
            recommendation = build_recommendation(closed_trades, winrate)
            strategy_version = normalize_strategy_version(trade.strategy_version)
            strategy_summaries[strategy_version] = (winrate, len(closed_trades), recommendation)
            insight = session.execute(
                select(StrategyInsight).where(StrategyInsight.trade_signal_id == trade.id)
            ).scalar_one_or_none()
            if insight is None:
                insight = StrategyInsight(
                    trade_signal_id=trade.id,
                    scope=strategy_version,
                    winrate=winrate,
                    total_trades=len(closed_trades),
                    recommendation=recommendation,
                )
                session.add(insight)
            else:
                insight.scope = strategy_version
                insight.winrate = winrate
                insight.total_trades = len(closed_trades)
                insight.recommendation = recommendation
        session.commit()

        if closed_now > 0:
            detail_lines = [format_closed_trade_detail(trade) for trade in recently_closed]
            summary_lines = []
            for strategy_version, (winrate, total_trades, recommendation) in sorted(strategy_summaries.items()):
                summary_lines.append(
                    f"{strategy_version}: {winrate:.2f}% trên {total_trades} lệnh. Đề xuất: {recommendation}"
                )
            send_telegram_message(
                settings.telegram_bot_token,
                settings.telegram_chat_id,
                (
                    f"Cập nhật kết quả lệnh.\n"
                    f"Số lệnh vừa đóng: {closed_now}\n"
                    f"Chi tiết lệnh vừa đóng:\n"
                    + "\n\n".join(detail_lines)
                    + "\n\nWinrate cập nhật:\n"
                    + "\n".join(summary_lines)
                ),
            )
        if strategy_summaries:
            compact = ", ".join(
                f"{strategy_version}={winrate:.2f}%/{total_trades}"
                for strategy_version, (winrate, total_trades, _) in sorted(strategy_summaries.items())
            )
            return f"Closed now: {closed_now}. Strategy winrates: {compact}."
        return f"Closed now: {closed_now}."


def _run_daily_summary_sql_legacy() -> str:
    init_db()
    tz = ZoneInfo(settings.timezone)
    now_local = datetime.now(tz)
    target_date = (now_local - timedelta(days=1)).date()
    start_local = datetime(target_date.year, target_date.month, target_date.day)
    end_local = start_local + timedelta(days=1)

    with SessionLocal() as session:
        trades = session.execute(
            select(TradeSignal).where(
                TradeSignal.status == "CLOSED",
                TradeSignal.close_time >= start_local,
                TradeSignal.close_time < end_local,
            )
        ).scalars().all()

        total = len(trades)
        wins = sum(1 for trade in trades if trade.outcome == "WIN")
        losses = sum(1 for trade in trades if trade.outcome == "LOSS")
        total_r = round(sum(trade.pnl_r or 0 for trade in trades), 2)
        winrate = round((wins / total) * 100, 2) if total else 0.0
        notes = (
            "Ngày này không có lệnh đóng."
            if total == 0
            else "Báo cáo tự động theo kết quả các lệnh đã đóng trong ngày."
        )

        existing = session.execute(select(DailySummary).where(DailySummary.summary_date == target_date)).scalar_one_or_none()
        if existing is None:
            existing = DailySummary(
                summary_date=target_date,
                total_trades=total,
                wins=wins,
                losses=losses,
                winrate=winrate,
                total_r=total_r,
                notes=notes,
            )
            session.add(existing)
        else:
            existing.total_trades = total
            existing.wins = wins
            existing.losses = losses
            existing.winrate = winrate
            existing.total_r = total_r
            existing.notes = notes
        session.commit()

        send_telegram_message(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
            (
                f"Báo cáo ngày {target_date}\n"
                f"Tổng lệnh: {total}\n"
                f"Lệnh thắng: {wins}\n"
                f"Lệnh thua: {losses}\n"
                f"Winrate: {winrate:.2f}%\n"
                f"Tổng R: {total_r:.2f}"
            ),
        )
        return f"Daily summary updated for {target_date}."


def evaluate_xau_trades(storage, trades: list[TradeSignal]) -> list[TradeSignal]:
    """Replay PENDING/OPEN XAU paper trades on Bitget candles; return the ones closed in this run."""
    if not trades:
        return []
    candles = fetch_xau_candles(limit=1000)
    params = xau_params()
    closed_now: list[TradeSignal] = []
    for trade in trades:
        setup = XauSetup.from_json(trade.setup_json)
        if candles and candles[0].open_time > setup.signal_close_time:
            # History window no longer reaches the signal: leave the trade untouched instead of guessing.
            logger.warning("XAU trade #%s: candle history starts after its signal, skipped.", trade.id)
            continue
        result = replay_setup(setup, candles, params)
        if result.status == trade.status:
            continue
        side_label = SIDE_LABELS.get(trade.side, trade.side)
        if result.status == "CANCELLED":
            trade.status = "CANCELLED"
            trade.close_time = utc_to_local_naive(setup.expires_at)
            storage.update_trade_signal(trade)
            message = f"[{trade.symbol}] PAPER #{trade.id} {side_label}: huỷ lệnh chờ, giá không retest {trade.entry_price:.2f}."
            send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)
        elif result.status == "OPEN":
            trade.status = "OPEN"
            storage.update_trade_signal(trade)
            message = (
                f"[{trade.symbol}] PAPER #{trade.id} {side_label}: đã khớp {trade.entry_price:.2f} "
                f"lúc {utc_to_local_naive(result.fill_time):%H:%M}. SL {trade.stop_loss:.2f} | TP {trade.take_profit:.2f}"
            )
            send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)
        elif result.status == "CLOSED":
            trade.status = "CLOSED"
            trade.outcome = "WIN" if result.pnl_r > 0 else "LOSS"
            trade.close_price = result.close_price
            trade.close_time = utc_to_local_naive(result.close_time)
            trade.pnl_r = result.pnl_r
            storage.update_trade_signal(trade)
            closed_now.append(trade)
    return closed_now


def evaluate_xau_trend_trades(storage, trades: list[TradeSignal]) -> list[TradeSignal]:
    """Advance OPEN D1 trend paper trades bar by bar; return the ones closed in this run."""
    if not trades:
        return []
    bars = load_xau_daily_bars()
    if not bars:
        return []
    params = xau_trend_params()
    closed_now: list[TradeSignal] = []
    for trade in trades:
        position = TrendPosition.from_json(trade.setup_json)
        if bars[0].day > position.last_day:
            # Bars after last_day may be missing: never trail or close on an incomplete history.
            logger.warning("XAU trend trade #%s: daily history starts after %s, skipped.", trade.id, position.last_day)
            continue
        update = advance_trend(position, bars, params)
        if update.position == position:
            continue
        previous_stop = trade.stop_loss
        trade.stop_loss = update.position.stop_loss
        trade.setup_json = update.position.to_json()
        if update.closed:
            trade.status = "CLOSED"
            trade.outcome = "WIN" if update.pnl_r > 0 else "LOSS"
            trade.close_price = update.close_price
            trade.close_time = end_of_utc_day(update.close_day)
            trade.pnl_r = update.pnl_r
            storage.update_trade_signal(trade)
            closed_now.append(trade)
            continue
        storage.update_trade_signal(trade)
        if trade.stop_loss != previous_stop:
            message = (
                f"[{trade.symbol}] PAPER #{trade.id} Xu hướng D1 {SIDE_LABELS.get(trade.side, trade.side)}: "
                f"dời SL {previous_stop:.2f} -> {trade.stop_loss:.2f}"
            )
            send_telegram_message(settings.telegram_bot_token, settings.telegram_chat_id, message)
    return closed_now


def run_trade_evaluation() -> str:
    storage = init_storage()
    all_open_trades = storage.list_open_trades()
    xau_trades = [trade for trade in all_open_trades if trade.strategy_version == XAU_STRATEGY_VERSION]
    if settings.xau_session_enabled:
        xau_trades += [trade for trade in storage.list_pending_trades() if trade.strategy_version == XAU_STRATEGY_VERSION]
    trend_trades = [trade for trade in all_open_trades if trade.strategy_version == XAU_TREND_VERSION]
    open_trades = [trade for trade in all_open_trades if trade.strategy_version not in PAPER_STRATEGIES]
    candles_by_timeframe: dict[tuple[str, str], list[Candle]] = {}
    recently_closed: list[TradeSignal] = evaluate_xau_trades(storage, xau_trades)
    recently_closed += evaluate_xau_trend_trades(storage, trend_trades)
    sync_xau_live(storage)  # after the paper trend moved its stop, so the exchange stop follows
    for trade in open_trades:
        candle_key = (trade.symbol, trade.timeframe)
        if candle_key not in candles_by_timeframe:
            candles_by_timeframe[candle_key] = fetch_klines(trade.symbol, trade.timeframe, limit=500)
        result = resolve_trade_with_candles(trade, candles_by_timeframe[candle_key])
        if result is None:
            continue
        outcome, close_price, close_time = result
        trade.status = "CLOSED"
        trade.outcome = outcome
        trade.close_price = close_price
        trade.close_time = close_time
        trade.pnl_r = trade.risk_reward if outcome == "WIN" else -1.0
        trade.strategy_version = normalize_strategy_version(trade.strategy_version)
        storage.update_trade_signal(trade)
        recently_closed.append(trade)

    closed_now = len(recently_closed)
    if closed_now == 0:
        return "Closed now: 0."

    all_closed_trades = storage.list_closed_trades()
    if not all_closed_trades:
        return "No closed trades available yet."

    strategy_summaries: dict[str, tuple[float, int, str]] = {}
    for trade in recently_closed:
        closed_trades = [
            candidate
            for candidate in sorted(
                all_closed_trades,
                key=lambda item: item.close_time or datetime.min,
                reverse=True,
            )
            if normalize_strategy_version(candidate.strategy_version) == normalize_strategy_version(trade.strategy_version)
        ][:30]
        wins = sum(1 for candidate in closed_trades if candidate.outcome == "WIN")
        winrate = round((wins / len(closed_trades)) * 100, 2)
        recommendation = build_recommendation(closed_trades, winrate)
        strategy_version = normalize_strategy_version(trade.strategy_version)
        strategy_summaries[strategy_version] = (winrate, len(closed_trades), recommendation)
        storage.upsert_strategy_insight(
            StrategyInsight(
                trade_signal_id=trade.id,
                scope=strategy_version,
                winrate=winrate,
                total_trades=len(closed_trades),
                recommendation=recommendation,
            )
        )

    detail_lines = [format_closed_trade_detail(trade) for trade in recently_closed]
    summary_lines = []
    for strategy_version, (winrate, total_trades, recommendation) in sorted(strategy_summaries.items()):
        summary_lines.append(
            f"{strategy_version}: {winrate:.2f}% trên {total_trades} lệnh. Đề xuất: {recommendation}"
        )
    send_telegram_message(
        settings.telegram_bot_token,
        settings.telegram_chat_id,
        (
            f"Cập nhật kết quả lệnh.\n"
            f"Số lệnh vừa đóng: {closed_now}\n"
            f"Chi tiết lệnh vừa đóng:\n"
            + "\n\n".join(detail_lines)
            + "\n\nWinrate cập nhật:\n"
            + "\n".join(summary_lines)
        ),
    )
    try:
        maybe_send_ai_trade_reviews(storage, recently_closed, all_closed_trades)
    except Exception:
        pass
    compact = ", ".join(
        f"{strategy_version}={winrate:.2f}%/{total_trades}"
        for strategy_version, (winrate, total_trades, _) in sorted(strategy_summaries.items())
    )
    return f"Closed now: {closed_now}. Strategy winrates: {compact}."


def daily_stats(trades: list[TradeSignal]) -> tuple[int, int, int, float, float]:
    """(total, wins, losses, winrate %, total R) of closed trades."""
    total = len(trades)
    wins = sum(1 for trade in trades if trade.outcome == "WIN")
    losses = sum(1 for trade in trades if trade.outcome == "LOSS")
    total_r = round(sum(trade.pnl_r or 0 for trade in trades), 2)
    winrate = round((wins / total) * 100, 2) if total else 0.0
    return total, wins, losses, winrate, total_r


def format_daily_report(title: str, stats: tuple[int, int, int, float, float]) -> str:
    total, wins, losses, winrate, total_r = stats
    return (
        f"{title}\n"
        f"Tổng lệnh: {total}\n"
        f"Lệnh thắng: {wins}\n"
        f"Lệnh thua: {losses}\n"
        f"Winrate: {winrate:.2f}%\n"
        f"Tổng R: {total_r:.2f}"
    )


def london_atr_pct(trade: TradeSignal) -> float | None:
    """ATR tag stored with the setup; None for older trades recorded before the tag existed."""
    try:
        value = json.loads(trade.setup_json or "{}").get("atr_pct")
    except (json.JSONDecodeError, AttributeError) as exc:
        logger.warning("XAU trade #%s: unreadable setup_json (%s).", trade.id, exc)
        return None
    return float(value) if value is not None else None


def format_xau_daily_report(target_date: date, london_trades: list[TradeSignal], trend_trades: list[TradeSignal]) -> str:
    threshold = settings.xau_session_min_atr_pct
    passed = [t for t in london_trades if (london_atr_pct(t) or 0.0) >= threshold]
    low_vol = [t for t in london_trades if london_atr_pct(t) is not None and london_atr_pct(t) < threshold]
    lines = [
        format_daily_report(f"Báo cáo ngày {target_date} - XAU London (PAPER, R đã trừ phí)", daily_stats(london_trades)),
        f"- Đạt lọc ATR >= {threshold:.2f}%: {len(passed)} lệnh, {daily_stats(passed)[4]:+.2f}R",
        f"- Biến động thấp (chỉ theo dõi): {len(low_vol)} lệnh, {daily_stats(low_vol)[4]:+.2f}R",
    ]
    if settings.xau_trend_enabled or trend_trades:
        lines.append("")
        lines.append(format_daily_report("XAU Xu hướng D1 (PAPER, R đã trừ phí)", daily_stats(trend_trades)))
    return "\n".join(lines)


def run_daily_summary() -> str:
    storage = init_storage()
    tz = ZoneInfo(settings.timezone)
    now_local = datetime.now(tz)
    target_date = (now_local - timedelta(days=1)).date()
    start_local = datetime(target_date.year, target_date.month, target_date.day)
    end_local = start_local + timedelta(days=1)

    trades = storage.list_closed_trades_between(start_local, end_local)
    # XAU paper trades get their own report so they never mix with the live bot's stats.
    london_trades = [trade for trade in trades if trade.strategy_version == XAU_STRATEGY_VERSION]
    trend_trades = [trade for trade in trades if trade.strategy_version == XAU_TREND_VERSION]
    main_trades = [trade for trade in trades if trade.strategy_version not in PAPER_STRATEGIES]

    main_stats = daily_stats(main_trades)
    total, wins, losses, winrate, total_r = main_stats
    notes = (
        "Ngày này không có lệnh đóng."
        if total == 0
        else "Báo cáo tự động theo kết quả các lệnh đã đóng trong ngày."
    )
    storage.upsert_daily_summary(
        DailySummary(
            summary_date=target_date,
            total_trades=total,
            wins=wins,
            losses=losses,
            winrate=winrate,
            total_r=total_r,
            notes=notes,
        )
    )
    send_telegram_message(
        settings.telegram_bot_token,
        settings.telegram_chat_id,
        format_daily_report(f"Báo cáo ngày {target_date}", main_stats),
    )

    if settings.xau_session_enabled or settings.xau_trend_enabled or london_trades or trend_trades:
        send_telegram_message(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
            format_xau_daily_report(target_date, london_trades, trend_trades),
        )
    return f"Daily summary updated for {target_date}."
