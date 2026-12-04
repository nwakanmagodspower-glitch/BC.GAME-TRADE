from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from math import floor
from statistics import mean
from typing import Sequence

from app.integrations.market_data.base import BookTicker, Candle, DepthSnapshot, MarketTick
from app.integrations.market_data.five_second_bar import FiveSecondBar, FiveSecondBarAggregator


def _ema(values: list[float], period: int) -> float:
    if not values:
        raise ValueError('values required')
    alpha = 2 / (period + 1)
    value = values[0]
    for current in values[1:]:
        value = (current * alpha) + (value * (1 - alpha))
    return value


def _rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        raise ValueError('not enough closes for RSI')
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    seed = deltas[:period]
    avg_gain = sum(max(d, 0.0) for d in seed) / period
    avg_loss = sum(max(-d, 0.0) for d in seed) / period
    for d in deltas[period:]:
        avg_gain = ((avg_gain * (period - 1)) + max(d, 0.0)) / period
        avg_loss = ((avg_loss * (period - 1)) + max(-d, 0.0)) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _atr_pct(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < period + 1:
        raise ValueError('not enough candles for ATR')
    trs: list[float] = []
    for previous, current in zip(candles[-period - 1:-1], candles[-period:]):
        tr = max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        )
        trs.append(tr)
    close = candles[-1].close
    return (mean(trs) / close * 100.0) if close else 0.0


def _structure(candles: list[Candle]) -> str:
    if len(candles) < 6:
        return 'UNKNOWN'
    recent = candles[-6:]
    highs = [c.high for c in recent]
    lows = [c.low for c in recent]
    higher_highs = sum(1 for a, b in zip(highs, highs[1:]) if b > a)
    higher_lows = sum(1 for a, b in zip(lows, lows[1:]) if b > a)
    lower_highs = sum(1 for a, b in zip(highs, highs[1:]) if b < a)
    lower_lows = sum(1 for a, b in zip(lows, lows[1:]) if b < a)
    if higher_highs >= 3 and higher_lows >= 3:
        return 'BULLISH'
    if lower_highs >= 3 and lower_lows >= 3:
        return 'BEARISH'
    return 'RANGE'


@dataclass(frozen=True)
class MicrostructureFeatureSnapshot:
    # Slow regime context (from 1m candles if available, else 5s bars)
    ema_fast: float
    ema_slow: float
    rsi_14: float
    atr_14_pct: float
    momentum_5m_pct: float
    structure: str

    # Fast microstructure (Top-of-book & depth)
    mid_price: float
    spread: float
    spread_bps: float
    obi_top: float  # (bid_qty - ask_qty) / (bid_qty + ask_qty)
    obi_l5: float   # Weighted top 5 levels imbalance
    microprice: float
    microprice_dev_bps: float  # (microprice - mid_price) / mid_price * 10,000

    # Fast trade flow
    tfi_1s: float | None  # Trade flow imbalance over last 1s
    tfi_5s: float | None  # Trade flow imbalance over last 5s
    trade_count_1s: int
    trade_count_5s: int
    volume_5s: float

    # Short-term returns & velocity
    return_250ms_bps: float
    return_500ms_bps: float
    return_1s_bps: float
    return_2s_bps: float
    return_5s_bps: float
    velocity_1s_bps: float
    acceleration_1s_bps: float

    # Liquidity dynamics
    bid_depth_l5_qty: float
    ask_depth_l5_qty: float
    liquidity_delta_l5_pct: float  # 1s change in total top 5 depth

    # 5-Second Bar Micro-Regime (synthesized from trade ticks)
    bar_5s_return: float = 0.0
    bar_5s_range: float = 0.0
    bar_5s_taker_ratio: float = 0.5
    bar_5s_ema_fast: float = 0.0
    bar_5s_ema_slow: float = 0.0
    bar_5s_rsi_14: float = 50.0
    bar_5s_momentum_3bar: float = 0.0
    lead_range_dollars: float = 0.0
    delta_1s_usd: float = 0.0
    delta_2s_usd: float = 0.0
    delta_5s_usd: float = 0.0
    delta_10s_usd: float = 0.0
    delta_30s_usd: float = 0.0
    range_20s: float = 0.0

    # Synthetic Station & Sequence Analysis
    internal_velocity_usd: float = 0.0      # v_t = (P_t - P_{t-1}) / dt in USD/sec
    internal_acceleration_usd: float = 0.0  # a_t = v_t - v_{t-1} in USD/sec^2
    station_barrier_lower: float = 0.0      # Lower station boundary ($)
    station_barrier_upper: float = 0.0      # Upper station boundary ($)
    station_barrier_dist_upper: float = 25.0 # Distance to upper barrier ($)
    station_barrier_dist_lower: float = 25.0 # Distance to lower barrier ($)
    station_nearest_barrier_dist: float = 25.0 # Distance to nearest barrier ($)
    station_nearest_barrier_type: str = "NONE" # "UPPER" or "LOWER"
    station_travel_time_seconds: float | None = None # Estimated seconds to barrier (dist / |v|)
    station_channel_progress: float = 0.5   # 0.0 to 1.0 position within station channel
    round_phase: str = "UNKNOWN"            # "BETTING", "PRICE_LOCK", etc.
    round_elapsed_seconds: float = 0.0      # Elapsed seconds into round
    round_remaining_seconds: float = 5.0    # Remaining seconds
    round_progress_pct: float = 0.0         # Fraction of round elapsed
    phase_aligned: bool = False             # Whether synchronized with DeTrade round clock
    regime_classification: str = "NEUTRAL"  # "SURGE_BREAKOUT", "BOUNDED_BOUNCE", "NEUTRAL_CHOP"
    fractal_efficiency_5s: float = 0.5      # Kaufman fractal efficiency (net delta / total tick path)
    micro_tick_streak: int = 0              # Consecutive micro-ticks in same direction (+up, -down)
    speed_convexity: float = 1.0            # Ratio of 1s velocity to 5s avg velocity
    pullback_from_extremum: float = 0.0     # USD distance from 5s extremum
    projected_expiry_drift_usd: float = 0.0 # Mathematically projected USD delta across [T_start -> T_expiry]

    def to_dict(self) -> dict:
        return asdict(self)


def calculate_obi_top(book: BookTicker) -> float:
    total = book.best_bid_qty + book.best_ask_qty
    if total <= 0:
        return 0.0
    return (book.best_bid_qty - book.best_ask_qty) / total


def calculate_obi_l5(depth: DepthSnapshot | None, fallback_book: BookTicker) -> float:
    if not depth or not depth.bids or not depth.asks:
        return calculate_obi_top(fallback_book)

    weights = [1.0, 0.5, 0.3333, 0.25, 0.2]
    weighted_bid_qty = sum(b.quantity * weights[i] for i, b in enumerate(depth.bids[:5]))
    weighted_ask_qty = sum(a.quantity * weights[i] for i, a in enumerate(depth.asks[:5]))

    total = weighted_bid_qty + weighted_ask_qty
    if total <= 0:
        return 0.0
    return (weighted_bid_qty - weighted_ask_qty) / total


def calculate_microprice(book: BookTicker) -> float:
    total_qty = book.best_bid_qty + book.best_ask_qty
    if total_qty <= 0:
        return book.mid_price
    # Microprice weighted by opposing depth
    return (book.best_bid_qty * book.best_ask_price + book.best_ask_qty * book.best_bid_price) / total_qty


def calculate_tfi(ticks: Sequence[MarketTick], now: datetime, lookback_seconds: float) -> tuple[float | None, int, float]:
    cutoff = now.timestamp() - lookback_seconds
    window_ticks = [t for t in ticks if t.event_time.timestamp() >= cutoff and t.quantity > 0]

    if not window_ticks:
        return None, 0, 0.0

    buy_qty = sum(t.quantity for t in window_ticks if t.is_buyer_maker is False)
    sell_qty = sum(t.quantity for t in window_ticks if t.is_buyer_maker is True)
    neutral_qty = sum(t.quantity for t in window_ticks if t.is_buyer_maker is None)
    total_qty = buy_qty + sell_qty + neutral_qty

    if total_qty <= 0:
        return 0.0, len(window_ticks), 0.0

    effective_buy = buy_qty + (neutral_qty * 0.5)
    effective_sell = sell_qty + (neutral_qty * 0.5)
    tfi = (effective_buy - effective_sell) / total_qty
    return tfi, len(window_ticks), total_qty


def _find_historical_price(
    books: Sequence[BookTicker],
    ticks: Sequence[MarketTick],
    target_time_ts: float,
) -> float | None:
    if books:
        candidates = [b for b in books if b.event_time.timestamp() <= target_time_ts]
        if candidates:
            return max(candidates, key=lambda b: b.event_time.timestamp()).mid_price
    if ticks:
        candidates = [t for t in ticks if t.event_time.timestamp() <= target_time_ts]
        if candidates:
            return max(candidates, key=lambda t: t.event_time.timestamp()).price
    return None


def _find_historical_mid(books: Sequence[BookTicker], target_time_ts: float) -> float | None:
    if not books:
        return None
    # Find closest book ticker before or at target_time_ts
    candidates = [b for b in books if b.event_time.timestamp() <= target_time_ts]
    if not candidates:
        return None
    closest = max(candidates, key=lambda b: b.event_time.timestamp())
    return closest.mid_price


def build_microstructure_features(
    candles: Sequence[Candle] | None = None,
    latest_book: BookTicker | None = None,
    book_history: Sequence[BookTicker] = (),
    depth: DepthSnapshot | None = None,
    depth_history: Sequence[DepthSnapshot] = (),
    recent_ticks: Sequence[MarketTick] = (),
    now: datetime | None = None,
    bars_5s: Sequence[FiveSecondBar] | None = None,
    bar_metrics_5s: dict[str, Any] | None = None,
    *,
    is_synthetic: bool = False,
    round_context: Any = None,
) -> MicrostructureFeatureSnapshot:
    if latest_book is None:
        raise ValueError('latest_book is required for microstructure features')
    if now is None:
        now = datetime.now(timezone.utc)

    # 1. 5-Second Candlestick Synthesis & Micro-Regime
    if bars_5s is None and recent_ticks:
        agg = FiveSecondBarAggregator(max_bars=60)
        sorted_ticks = sorted(recent_ticks, key=lambda x: x.event_time.timestamp())
        for t in sorted_ticks:
            agg.add_trade(
                price=t.price,
                quantity=t.quantity,
                is_buyer_maker=bool(t.is_buyer_maker) if t.is_buyer_maker is not None else False,
                event_time_ts=t.event_time.timestamp(),
            )
        bars_5s = agg.get_closed_bars()
        if bar_metrics_5s is None:
            bar_metrics_5s = agg.get_metrics()

    last_5s_bar = bars_5s[-1] if bars_5s else None
    bar_5s_return = last_5s_bar.return_usd if last_5s_bar else 0.0
    bar_5s_range = last_5s_bar.range if last_5s_bar else 0.0
    bar_5s_taker_ratio = last_5s_bar.taker_ratio if last_5s_bar else 0.5

    b_metrics = bar_metrics_5s or {}
    mid = latest_book.mid_price
    bar_5s_ema_fast = float(b_metrics.get('ema_fast_9') or mid)
    bar_5s_ema_slow = float(b_metrics.get('ema_slow_21') or mid)
    bar_5s_rsi_14 = float(b_metrics.get('rsi_14') or 50.0)
    bar_5s_momentum_3bar = float(b_metrics.get('momentum_3bar_usd') or bar_5s_return)

    # 2. Slow Regime Context (1m candles if available and not pure synthetic, else 5s micro-regime)
    closed = [c for c in (candles or ()) if c.closed]
    if not is_synthetic and len(closed) >= 55:
        closes = [c.close for c in closed]
        price = closes[-1]
        ema_fast = _ema(closes[-30:], 9)
        ema_slow = _ema(closes[-55:], 21)
        rsi_14 = _rsi(closes, 14)
        atr_14_pct = _atr_pct(closed, 14)
        momentum_5m_pct = ((price / closes[-6]) - 1.0) * 100.0 if closes[-6] else 0.0
        structure = _structure(closed)
    else:
        ema_fast = bar_5s_ema_fast
        ema_slow = bar_5s_ema_slow
        rsi_14 = bar_5s_rsi_14
        atr_14_pct = (bar_5s_range / mid * 100.0) if mid > 0 else 0.05
        momentum_5m_pct = (bar_5s_momentum_3bar / mid * 100.0) if mid > 0 else 0.0
        structure = 'BULLISH' if bar_5s_return > 0 else ('BEARISH' if bar_5s_return < 0 else 'FLAT')

    # 3. Fast Microstructure Top-of-Book & Depth
    if is_synthetic:
        # Decouple spot-only assumptions in pure synthetic mode
        spread = 0.0
        spread_bps = 0.0
        obi_top = 0.0
        obi_l5 = 0.0
        microprice = mid
        microprice_dev_bps = 0.0
    else:
        spread = latest_book.spread
        spread_bps = latest_book.spread_bps
        obi_top = calculate_obi_top(latest_book)
        obi_l5 = calculate_obi_l5(depth, latest_book)
        microprice = calculate_microprice(latest_book)
        microprice_dev_bps = ((microprice - mid) / mid * 10000.0) if mid > 0 else 0.0

    # 4. Fast Trade Flow
    tfi_1s, count_1s, _ = calculate_tfi(recent_ticks, now, lookback_seconds=1.0)
    tfi_5s, count_5s, vol_5s = calculate_tfi(recent_ticks, now, lookback_seconds=5.0)

    # 5. Returns, Velocity, Acceleration
    now_ts = now.timestamp()
    p_now = mid

    p_250ms = _find_historical_price(book_history, recent_ticks, now_ts - 0.25) or p_now
    p_500ms = _find_historical_price(book_history, recent_ticks, now_ts - 0.50) or p_now
    p_1s = _find_historical_price(book_history, recent_ticks, now_ts - 1.00) or p_now
    p_2s = _find_historical_price(book_history, recent_ticks, now_ts - 2.00) or p_now
    p_5s = _find_historical_price(book_history, recent_ticks, now_ts - 5.00) or p_now

    ret_250ms_bps = ((p_now - p_250ms) / p_250ms * 10000.0) if p_250ms > 0 else 0.0
    ret_500ms_bps = ((p_now - p_500ms) / p_500ms * 10000.0) if p_500ms > 0 else 0.0
    ret_1s_bps = ((p_now - p_1s) / p_1s * 10000.0) if p_1s > 0 else 0.0
    ret_2s_bps = ((p_now - p_2s) / p_2s * 10000.0) if p_2s > 0 else 0.0
    ret_5s_bps = ((p_now - p_5s) / p_5s * 10000.0) if p_5s > 0 else 0.0

    velocity_1s_bps = ret_1s_bps  # bps per 1s
    delta_1s_usd = round(p_now - p_1s, 4)
    delta_2s_usd = round(p_now - p_2s, 4)
    delta_5s_usd = round(p_now - p_5s, 4)

    p_10s = _find_historical_price(book_history, recent_ticks, now_ts - 10.00)
    p_30s = _find_historical_price(book_history, recent_ticks, now_ts - 30.00)
    if p_10s is None and bars_5s and len(bars_5s) >= 2:
        p_10s = bars_5s[-2].close
    if p_30s is None and bars_5s and len(bars_5s) >= 6:
        p_30s = bars_5s[-6].close
    p_10s = p_10s or p_5s
    p_30s = p_30s or p_10s

    delta_10s_usd = round(p_now - p_10s, 4)
    delta_30s_usd = round(p_now - p_30s, 4)

    # Compute live lead range over the last 5 seconds and 20 seconds from ticks
    recent_5s_ticks = [t for t in recent_ticks if t.event_time.timestamp() >= now_ts - 5.0] if recent_ticks else []
    if recent_5s_ticks:
        live_lead_range = max(t.price for t in recent_5s_ticks) - min(t.price for t in recent_5s_ticks)
    else:
        live_lead_range = abs(delta_5s_usd)
    lead_range_dollars = round(max(bar_5s_range, live_lead_range), 4)
    if bar_5s_range <= 0.0:
        bar_5s_range = lead_range_dollars
    if bar_5s_return == 0.0 and abs(delta_5s_usd) > 0.0:
        bar_5s_return = delta_5s_usd

    recent_20s_ticks = [t for t in recent_ticks if t.event_time.timestamp() >= now_ts - 20.0] if recent_ticks else []
    if recent_20s_ticks:
        range_20s = round(max(t.price for t in recent_20s_ticks) - min(t.price for t in recent_20s_ticks), 4)
    elif bars_5s and len(bars_5s) >= 4:
        recent_4_bars = bars_5s[-4:]
        range_20s = round(max(b.high for b in recent_4_bars) - min(b.low for b in recent_4_bars), 4)
    else:
        range_20s = round(max(bar_5s_range, lead_range_dollars), 4)

    # Velocity 500ms ago
    p_1s_500ms_ago = _find_historical_price(book_history, recent_ticks, now_ts - 1.50) or p_500ms
    prev_velocity_1s_bps = ((p_500ms - p_1s_500ms_ago) / p_1s_500ms_ago * 10000.0) if p_1s_500ms_ago > 0 else 0.0
    acceleration_1s_bps = velocity_1s_bps - prev_velocity_1s_bps

    # Internal tick-by-tick velocity and acceleration in USD/second
    if recent_ticks and len(recent_ticks) >= 2:
        t0 = recent_ticks[-1]
        t1 = recent_ticks[-2]
        dt0 = max(0.05, t0.event_time.timestamp() - t1.event_time.timestamp())
        v0 = (t0.price - t1.price) / dt0
        internal_velocity_usd = round(v0, 4)
        if len(recent_ticks) >= 3:
            t2 = recent_ticks[-3]
            dt1 = max(0.05, t1.event_time.timestamp() - t2.event_time.timestamp())
            v1 = (t1.price - t2.price) / dt1
            internal_acceleration_usd = round(v0 - v1, 4)
        else:
            internal_acceleration_usd = 0.0
    else:
        internal_velocity_usd = round(delta_1s_usd, 4)
        internal_acceleration_usd = round(delta_1s_usd - (delta_2s_usd - delta_1s_usd), 4)

    # 5b. Kaufman Fractal Efficiency, Micro-Streak, Speed Convexity & Wick Analysis
    if recent_5s_ticks and len(recent_5s_ticks) >= 2:
        tick_path_5s = sum(
            abs(recent_5s_ticks[i].price - recent_5s_ticks[i - 1].price)
            for i in range(1, len(recent_5s_ticks))
        )
        net_delta_5s = abs(recent_5s_ticks[-1].price - recent_5s_ticks[0].price)
        fractal_efficiency_5s = round(net_delta_5s / max(tick_path_5s, 0.01), 3)
        max_5s = max(t.price for t in recent_5s_ticks)
        min_5s = min(t.price for t in recent_5s_ticks)
        if delta_5s_usd > 0:
            pullback_from_extremum = round(max_5s - mid, 4)
        elif delta_5s_usd < 0:
            pullback_from_extremum = round(mid - min_5s, 4)
        else:
            pullback_from_extremum = 0.0
    else:
        fractal_efficiency_5s = 0.5
        pullback_from_extremum = 0.0

    micro_tick_streak = 0
    if recent_ticks and len(recent_ticks) >= 2:
        consec_dir = None
        streak = 0
        for i in range(len(recent_ticks) - 1, 0, -1):
            diff = recent_ticks[i].price - recent_ticks[i - 1].price
            if abs(diff) < 0.001:
                continue
            step_dir = 1 if diff > 0 else -1
            if consec_dir is None:
                consec_dir = step_dir
                streak = 1
            elif step_dir == consec_dir:
                streak += 1
            else:
                break
            if streak >= 6:
                break
        micro_tick_streak = streak * (consec_dir or 0)

    v_1s = delta_1s_usd
    v_5s = delta_5s_usd / 5.0
    if abs(v_5s) > 0.05:
        speed_convexity = round(v_1s / v_5s, 3)
    else:
        speed_convexity = 1.0 if abs(v_1s) <= 0.05 else (2.0 if v_1s > 0 else -2.0)

    # 6. Station Barrier Proximity ($1–$50, $50–$100, $100–$200 boundaries)
    station_width = 50.0
    station_barrier_lower = round(floor(mid / station_width) * station_width, 2)
    station_barrier_upper = round(station_barrier_lower + station_width, 2)
    station_barrier_dist_upper = round(station_barrier_upper - mid, 4)
    station_barrier_dist_lower = round(mid - station_barrier_lower, 4)
    station_nearest_barrier_dist = min(station_barrier_dist_upper, station_barrier_dist_lower)
    station_nearest_barrier_type = 'UPPER' if station_barrier_dist_upper <= station_barrier_dist_lower else 'LOWER'
    station_channel_progress = round((mid - station_barrier_lower) / station_width, 4)

    abs_v = abs(internal_velocity_usd) if abs(internal_velocity_usd) > 0.05 else abs(delta_1s_usd)
    if abs_v > 0.1:
        station_travel_time_seconds = round(station_nearest_barrier_dist / abs_v, 2)
    else:
        station_travel_time_seconds = None

    # 7. Phase Alignment (Synchronize with round elapsed time T_0 to T_resolve)
    round_phase = 'UNKNOWN'
    round_elapsed_seconds = 0.0
    round_remaining_seconds = 5.0
    round_progress_pct = 0.0
    phase_aligned = False
    if round_context is not None:
        try:
            round_phase = getattr(round_context, 'phase', 'UNKNOWN') or 'UNKNOWN'
            round_remaining_seconds = max(0.0, float(getattr(round_context, 'seconds_until_start', 5.0) or 5.0))
            duration = max(1.0, float(getattr(round_context, 'contract_duration_seconds', 5.0) or 5.0))
            round_elapsed_seconds = max(0.0, duration - round_remaining_seconds)
            round_progress_pct = min(1.0, max(0.0, round_elapsed_seconds / duration))
            phase_aligned = bool(getattr(round_context, 'is_fresh', False))
        except Exception:
            pass
    else:
        duration = 5.0

    # 7b. Dynamic Lead-Time Horizon Projection across [T_start -> T_expiry]
    # Integrates the expected price change Delta P over the exact 5.0s game window:
    # 1. Accounts for t_lead (remaining seconds before the game starts)
    # 2. Accounts for contract duration (exactly 5.0s game duration)
    # 3. Decays fast micro-velocity toward macro drift over the lead time
    t_lead = round_remaining_seconds
    v_micro = internal_velocity_usd if abs(internal_velocity_usd) > 0.05 else delta_1s_usd
    v_30s = (delta_30s_usd / 30.0) if abs(delta_30s_usd) > 0.05 else (bar_5s_return / 5.0)
    # Lead-Time Velocity Dampener: If scanning early (>5s before start) without multi-bar support,
    # isolated 1s micro-ticks tend to mean-revert before start rate locks in.
    if t_lead > 5.0 and abs(v_30s) < 0.04:
        v_micro = v_micro * 0.4
    decay_lead = max(0.05, min(1.0, 2.71828 ** (-0.23 * t_lead)))
    v_start = (v_micro * decay_lead) + (v_30s * (1.0 - decay_lead))
    int_decay = (1.0 - 2.71828 ** (-0.23 * duration)) / 0.23
    projected_expiry_drift_usd = round((v_start * int_decay) + (v_30s * (duration - int_decay)), 3)

    # 8. Mean-Reversion vs. Surge Breakout Detection
    regime_classification = 'NEUTRAL'
    eff_range = max(bar_5s_range, abs(delta_2s_usd), lead_range_dollars, range_20s)
    if is_synthetic:
        is_near_barrier = station_nearest_barrier_dist <= 1.20
        barrier_reversal = (
            (station_nearest_barrier_type == 'UPPER' and internal_velocity_usd < -0.15)
            or (station_nearest_barrier_type == 'LOWER' and internal_velocity_usd > 0.15)
        )
        barrier_deceleration = (internal_acceleration_usd * internal_velocity_usd < -0.5)

        if is_near_barrier and (barrier_reversal or barrier_deceleration):
            regime_classification = 'BOUNDED_BOUNCE'
        elif eff_range < 1.50 and abs(delta_2s_usd) < 0.80:
            regime_classification = 'NEUTRAL_CHOP'
        elif abs(delta_2s_usd) >= 1.50 and (
            (delta_2s_usd > 0 and internal_velocity_usd > 0 and velocity_1s_bps > 0)
            or (delta_2s_usd < 0 and internal_velocity_usd < 0 and velocity_1s_bps < 0)
        ):
            if (delta_2s_usd > 0 and station_barrier_dist_upper >= 0.50) or (delta_2s_usd < 0 and station_barrier_dist_lower >= 0.50):
                regime_classification = 'SURGE_BREAKOUT'
            else:
                regime_classification = 'BOUNDED_BOUNCE'
        else:
            regime_classification = 'NEUTRAL'

    # 9. Liquidity Dynamics (Order Book spot only)
    if is_synthetic:
        bid_depth_l5 = 0.0
        ask_depth_l5 = 0.0
        liquidity_delta_l5_pct = 0.0
    else:
        if depth and depth.bids and depth.asks:
            bid_depth_l5 = sum(b.quantity for b in depth.bids[:5])
            ask_depth_l5 = sum(a.quantity for a in depth.asks[:5])
        else:
            bid_depth_l5 = latest_book.best_bid_qty
            ask_depth_l5 = latest_book.best_ask_qty

        total_l5_now = bid_depth_l5 + ask_depth_l5
        past_depths = [d for d in depth_history if d.event_time.timestamp() <= now_ts - 1.0]
        if past_depths:
            old_d = max(past_depths, key=lambda d: d.event_time.timestamp())
            old_bids = sum(b.quantity for b in old_d.bids[:5])
            old_asks = sum(a.quantity for a in old_d.asks[:5])
            old_total = old_bids + old_asks
            liquidity_delta_l5_pct = ((total_l5_now - old_total) / old_total * 100.0) if old_total > 0 else 0.0
        else:
            liquidity_delta_l5_pct = 0.0

    return MicrostructureFeatureSnapshot(
        bar_5s_return=bar_5s_return,
        bar_5s_range=bar_5s_range,
        lead_range_dollars=bar_5s_range,
        bar_5s_taker_ratio=bar_5s_taker_ratio,
        bar_5s_ema_fast=bar_5s_ema_fast,
        bar_5s_ema_slow=bar_5s_ema_slow,
        bar_5s_rsi_14=bar_5s_rsi_14,
        bar_5s_momentum_3bar=bar_5s_momentum_3bar,
        ema_fast=ema_fast,
        ema_slow=ema_slow,
        rsi_14=rsi_14,
        atr_14_pct=atr_14_pct,
        momentum_5m_pct=momentum_5m_pct,
        structure=structure,
        mid_price=mid,
        spread=spread,
        spread_bps=spread_bps,
        obi_top=obi_top,
        obi_l5=obi_l5,
        microprice=microprice,
        microprice_dev_bps=microprice_dev_bps,
        tfi_1s=tfi_1s,
        tfi_5s=tfi_5s,
        trade_count_1s=count_1s,
        trade_count_5s=count_5s,
        volume_5s=vol_5s,
        return_250ms_bps=ret_250ms_bps,
        return_500ms_bps=ret_500ms_bps,
        return_1s_bps=ret_1s_bps,
        return_2s_bps=ret_2s_bps,
        return_5s_bps=ret_5s_bps,
        velocity_1s_bps=velocity_1s_bps,
        acceleration_1s_bps=acceleration_1s_bps,
        bid_depth_l5_qty=bid_depth_l5,
        ask_depth_l5_qty=ask_depth_l5,
        liquidity_delta_l5_pct=liquidity_delta_l5_pct,
        delta_1s_usd=delta_1s_usd,
        delta_2s_usd=delta_2s_usd,
        delta_5s_usd=delta_5s_usd,
        delta_10s_usd=delta_10s_usd,
        delta_30s_usd=delta_30s_usd,
        range_20s=range_20s,
        internal_velocity_usd=internal_velocity_usd,
        internal_acceleration_usd=internal_acceleration_usd,
        station_barrier_lower=station_barrier_lower,
        station_barrier_upper=station_barrier_upper,
        station_barrier_dist_upper=station_barrier_dist_upper,
        station_barrier_dist_lower=station_barrier_dist_lower,
        station_nearest_barrier_dist=station_nearest_barrier_dist,
        station_nearest_barrier_type=station_nearest_barrier_type,
        station_travel_time_seconds=station_travel_time_seconds,
        station_channel_progress=station_channel_progress,
        round_phase=round_phase,
        round_elapsed_seconds=round_elapsed_seconds,
        round_remaining_seconds=round_remaining_seconds,
        round_progress_pct=round_progress_pct,
        phase_aligned=phase_aligned,
        regime_classification=regime_classification,
        fractal_efficiency_5s=fractal_efficiency_5s,
        micro_tick_streak=micro_tick_streak,
        speed_convexity=speed_convexity,
        pullback_from_extremum=pullback_from_extremum,
        projected_expiry_drift_usd=projected_expiry_drift_usd,
    )
