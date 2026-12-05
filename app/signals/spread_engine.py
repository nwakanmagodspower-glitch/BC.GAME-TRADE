"""Quantitative Multi-Exchange Zero-Spread Engine (HIGH_LOW_V1) for BC.Game Classic High Low (type=1).

Built specifically for BC.Game / DeTrade's single-price (zero bid-ask spread) High Low game on:
  - BTC/USD: 30s (+85%), 2m (+80%)  [1m (+75%) skipped unless extreme edge]
  - SOL/USD: 15s (+85%), 30s (+80%) [5s excluded as human-latency trap]

Uses multi-exchange composite order-book imbalance (Binance Spot + Binance USDT-M Futures +
OKX Spot + OKX USDT-M Swap + Bybit Spot/Linear) mirroring DeTrade's 12-exchange composite index:
  1. Multi-Exchange Exhaustion Reversal / Support Bounce (holds positive edge out to +15s delay).
  2. Calm 3m Macro Overextension Reversal (selects 2m on BTC or 30s on SOL with 8s-10s entry window).
  3. Volatile 60s Range-Extreme 5s Spike Snapback (blocks slow grinds & runaway trends).
  4. Anti-Chase Multi-Exchange Order-Book Launch (spoof-wall, falling-knife & B-Book crowd guards).
  5. Stage-1 Two-Stage Pre-Alert (`armed_direction`) so users get a 10s-18s "👀 GET READY" heads-up.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from statistics import median
from typing import Any, Sequence

from app.core.config import get_settings
from app.integrations.detrade_spread import (
    SpreadContractOption,
    format_duration_label,
    get_pair_spec,
    normalize_game_market,
    spread_odds_registry,
)
from app.integrations.market_data.base import BookTicker, Candle, DepthSnapshot, MarketTick
from app.integrations.market_data.composite_book import CompositeBookSnapshot
from app.integrations.market_data.five_second_bar import FiveSecondBar
from app.models.entities import SignalDirection
from app.signals.microstructure.features import (
    _ema,
    _rsi,
    calculate_microprice,
    calculate_obi_l5,
    calculate_tfi,
)

SPREAD_ENGINE_VERSION = 'HIGH_LOW_V1'
HIGH_LOW_ENGINE_VERSION = SPREAD_ENGINE_VERSION


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


@dataclass(frozen=True)
class SpreadFeatures:
    game_market: str
    binance_symbol: str
    entry_price: float
    binance_mid: float | None
    binance_microprice: float | None
    detrade_price: float | None
    relative_lead_bps: float
    obi_l5: float
    tfi_5s: float
    delta_2s_bps: float
    delta_5s_bps: float
    delta_15s_bps: float
    delta_30s_bps: float
    fractal_efficiency: float
    ema_trend: str
    realized_15s_move: float
    realized_30s_move: float
    realized_60s_move: float
    crowd_up_ratio: float | None
    tfi_2s: float = 0.0
    basis_dislocation_bps: float = 0.0
    range_pos_10s: float = 0.5
    range_10s_bps: float = 0.0
    macro_1m_bias: str = 'NEUTRAL'
    macro_rsi_14: float = 50.0
    dual_feed_synced: bool = True
    range_15s_bps: float = 0.0
    range_30s_bps: float = 0.0
    delta_180s_bps: float = 0.0
    range_60s_bps: float = 0.0
    range_pos_30s: float = 0.5
    range_pos_60s: float = 0.5
    composite_obi: float | None = None
    futures_lead_bps: float = 0.0
    venue_agreement: float = 0.0
    fresh_venue_count: int = 1
    total_venue_count: int = 6
    external_obi: float | None = None
    external_venue_count: int = 0
    composite_includes_binance: bool = False
    has_live_range_sample: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SpreadDecision:
    direction: SignalDirection
    quality: str
    bull_score: int
    bear_score: int
    margin: int
    confidence_pct: int
    regime_label: str
    reason: str
    selected_option: SpreadContractOption | None
    entry_price: float
    target_price: float | None
    move_to_spread_ratio: float
    stake_tier: str = 'STANDARD'
    stake_recommendation: str = '⚡ Standard Stake'
    expected_value: float = 0.0
    win_prob_est: float = 0.5
    entry_window_seconds: int = 6
    armed_direction: str | None = None
    armed_reason: str | None = None
    armed_delay_seconds: int | None = None
    armed_payout_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'direction': self.direction.value,
            'quality': self.quality,
            'bull_score': self.bull_score,
            'bear_score': self.bear_score,
            'margin': self.margin,
            'confidence_pct': self.confidence_pct,
            'regime_label': self.regime_label,
            'reason': self.reason,
            'delay_seconds': self.selected_option.delay_seconds if self.selected_option else None,
            'spread': self.selected_option.spread if self.selected_option else None,
            'payout_pct': (
                self.selected_option.odds_for_direction(self.direction.value)
                if self.selected_option and self.direction in {SignalDirection.UP, SignalDirection.DOWN}
                else None
            ),
            'odds_source': self.selected_option.source if self.selected_option else None,
            'entry_price': self.entry_price,
            'target_price': self.target_price,
            'move_to_spread_ratio': round(self.move_to_spread_ratio, 3),
            'expected_value': round(self.expected_value, 4),
            'win_prob_est': round(self.win_prob_est, 4),
            'entry_window_seconds': self.entry_window_seconds,
            'armed_direction': self.armed_direction,
            'armed_reason': self.armed_reason,
            'armed_delay_seconds': self.armed_delay_seconds,
            'armed_payout_pct': self.armed_payout_pct,
            'stake_tier': self.stake_tier,
            'stake_recommendation': self.stake_recommendation,
        }


class _PriceSeries:
    """O(log N) binary-search timestamped price series for clean, bounce-free lookbacks."""

    __slots__ = ('_ts', '_prices')

    def __init__(self, pairs: list[tuple[float, float]]) -> None:
        if len(pairs) > 1 and any(pairs[i][0] < pairs[i - 1][0] for i in range(1, len(pairs))):
            pairs.sort(key=lambda item: item[0])
        self._ts = [p[0] for p in pairs]
        self._prices = [p[1] for p in pairs]

    def __len__(self) -> int:
        return len(self._ts)

    def has_coverage(self, target_ts: float, bars: Sequence[FiveSecondBar]) -> bool:
        if self._ts and self._ts[0] <= target_ts:
            return True
        if bars and bars[0].bucket_ts <= target_ts:
            return True
        return False

    def price_at(self, target_ts: float, bars: Sequence[FiveSecondBar], fallback: float) -> float:
        if self._ts:
            idx = bisect_right(self._ts, target_ts) - 1
            if idx >= 0:
                return self._prices[idx]
        if bars:
            for b in reversed(bars):
                if b.bucket_ts + 5 <= target_ts:
                    return b.close
                if b.bucket_ts <= target_ts:
                    return b.open
        return fallback

    def prices_since(self, cutoff_ts: float) -> list[float]:
        if not self._ts:
            return []
        idx = bisect_right(self._ts, cutoff_ts)
        if idx > 0 and self._ts[idx - 1] == cutoff_ts:
            idx -= 1
        return self._prices[idx:]

    def prices_and_span_since(self, cutoff_ts: float) -> tuple[list[float], float]:
        if not self._ts:
            return [], 0.0
        idx = bisect_right(self._ts, cutoff_ts)
        if idx > 0 and self._ts[idx - 1] == cutoff_ts:
            idx -= 1
        if idx >= len(self._ts):
            return [], 0.0
        span = max(0.0, self._ts[-1] - self._ts[idx])
        return self._prices[idx:], span


def _build_series(books: Sequence[BookTicker], ticks: Sequence[MarketTick]) -> _PriceSeries:
    if len(books) >= 3:
        return _PriceSeries([(b.event_time.timestamp(), calculate_microprice(b)) for b in books if b.mid_price > 0])
    return _PriceSeries([(t.event_time.timestamp(), t.price) for t in ticks if t.price > 0])


def _window_range_and_pos(
    series: _PriceSeries,
    bars: Sequence[FiveSecondBar],
    now_ts: float,
    seconds: float,
    current_price: float,
) -> tuple[float, float]:
    """Return (range_bps, range_position_0_to_1) over the last `seconds` without buffer truncation."""
    series_lo = series_hi = 0.0
    series_rng = 0.0
    prices, span = series.prices_and_span_since(now_ts - seconds)
    if len(prices) >= 3:
        series_lo, series_hi = min(prices), max(prices)
        if series_lo > 0:
            series_rng = round((series_hi - series_lo) / series_lo * 10000.0, 3)
            if span >= seconds * 0.75:
                pos = ((current_price - series_lo) / (series_hi - series_lo)) if series_hi > series_lo else 0.5
                return series_rng, round(max(0.0, min(1.0, pos)), 3)

    bar_lo = bar_hi = 0.0
    bar_rng = 0.0
    bar_count = max(1, round(seconds / 5.0))
    if bars and len(bars) >= 2:
        sub = bars[-bar_count:]
        bar_lo = min(b.low for b in sub)
        bar_hi = max(b.high for b in sub)
        if bar_lo > 0:
            bar_rng = round((bar_hi - bar_lo) / bar_lo * 10000.0, 3)

    if bar_rng >= series_rng and bar_hi > bar_lo > 0:
        lo = min(bar_lo, series_lo) if series_lo > 0 else bar_lo
        hi = max(bar_hi, series_hi) if series_hi > 0 else bar_hi
        rng = round((hi - lo) / lo * 10000.0, 3)
        pos = ((current_price - lo) / (hi - lo)) if hi > lo else 0.5
        return rng, round(max(0.0, min(1.0, pos)), 3)

    if series_hi > series_lo > 0:
        pos = ((current_price - series_lo) / (series_hi - series_lo))
        return series_rng, round(max(0.0, min(1.0, pos)), 3)
    return 0.0, 0.5


def _window_range_bps(series: _PriceSeries, bars: Sequence[FiveSecondBar], now_ts: float, seconds: float) -> float:
    ref_p = series._prices[-1] if series._prices else (bars[-1].close if bars else 1.0)
    rng, _ = _window_range_and_pos(series, bars, now_ts, seconds, ref_p)
    return rng


def _horizon_typical_move(
    bars: Sequence[FiveSecondBar],
    series: _PriceSeries,
    now_ts: float,
    horizon_seconds: int,
    ref_price: float,
) -> float:
    step = max(1, round(horizon_seconds / 5))
    window_bars = 36 if horizon_seconds >= 60 else 20
    recent_bars = list(bars[-window_bars:]) if bars else []
    hist_move = 0.0

    if len(recent_bars) > step + 2:
        closes = [b.close for b in recent_bars]
        abs_deltas = sorted(abs(closes[i + step] - closes[i]) for i in range(len(closes) - step))
        if abs_deltas:
            idx = min(len(abs_deltas) - 1, int(len(abs_deltas) * 0.65))
            hist_move = abs_deltas[idx]
    elif recent_bars:
        recent_ranges = [b.range for b in recent_bars[-12:] if b.range > 0]
        if recent_ranges:
            base_5s = median(recent_ranges)
            hist_move = base_5s * math.sqrt(max(1.0, horizon_seconds / 5.0)) * 1.25

    if hist_move <= 0:
        hist_move = ref_price * 0.00018 * math.sqrt(max(1.0, horizon_seconds / 15.0))

    prices_10s, span_10s = series.prices_and_span_since(now_ts - 10.0)
    if len(prices_10s) >= 3:
        range_10s = max(prices_10s) - min(prices_10s)
        live_scaled = range_10s * math.sqrt(max(1.0, horizon_seconds / 10.0)) * 0.85
        if live_scaled > hist_move:
            return 0.45 * hist_move + 0.55 * live_scaled
        if span_10s >= 7.5 and live_scaled < hist_move * 0.45 and len(prices_10s) >= 8:
            return 0.65 * hist_move + 0.35 * live_scaled

    return hist_move


def _compute_basis_dislocation_bps(
    bn_micro: float | None,
    dt_price: float | None,
    dt_ts: float | None,
    now_ts: float,
    bn_series: _PriceSeries,
    detrade_ticks: Sequence[MarketTick],
) -> float:
    if not bn_micro or not dt_price or dt_price <= 0:
        return 0.0
    if dt_ts is not None and abs(now_ts - dt_ts) > 4.0:
        return 0.0
    live_basis_bps = (bn_micro - dt_price) / dt_price * 10000.0
    if len(detrade_ticks) < 4 or len(bn_series) < 4:
        return 0.0

    pre_impulse = [t for t in detrade_ticks[-48:] if (now_ts - 30.0) <= t.event_time.timestamp() <= (now_ts - 2.5)]
    sample_ticks = pre_impulse if len(pre_impulse) >= 4 else list(detrade_ticks[-24:-2] or detrade_ticks[-24:])

    sample_bases: list[float] = []
    for dt_t in sample_ticks:
        t_sec = dt_t.event_time.timestamp()
        bn_p = bn_series.price_at(t_sec, (), 0.0)
        if bn_p > 0 and dt_t.price > 0:
            sample_bases.append((bn_p - dt_t.price) / dt_t.price * 10000.0)

    if len(sample_bases) < 3:
        bn_aligned = bn_series.price_at(dt_ts, (), bn_micro) if dt_ts else bn_micro
        if bn_aligned > 0:
            return round((bn_micro - bn_aligned) / bn_aligned * 10000.0, 3)
        return 0.0

    baseline_bps = median(sample_bases)
    return round(live_basis_bps - baseline_bps, 3)


def build_spread_features(
    game_market: str,
    *,
    detrade_book: BookTicker | None,
    detrade_ticks: Sequence[MarketTick],
    detrade_bars: Sequence[FiveSecondBar],
    binance_book: BookTicker | None,
    binance_depth: DepthSnapshot | None,
    binance_ticks: Sequence[MarketTick],
    binance_bars: Sequence[FiveSecondBar],
    binance_books: Sequence[BookTicker] = (),
    binance_candles: Sequence[Candle] | None = None,
    composite_book: CompositeBookSnapshot | None = None,
    now: datetime | None = None,
) -> SpreadFeatures:
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    norm_pair = normalize_game_market(game_market)
    spec = get_pair_spec(norm_pair)

    def _valid_pos(val: float | None) -> float | None:
        return val if (val is not None and math.isfinite(val) and val > 0) else None

    dt_price = _valid_pos(detrade_book.mid_price) if detrade_book else None
    dt_ts = detrade_book.event_time.timestamp() if (detrade_book and dt_price is not None) else None
    bn_mid = _valid_pos(binance_book.mid_price) if binance_book else None
    bn_micro = _valid_pos(calculate_microprice(binance_book)) if (binance_book and bn_mid is not None) else None

    entry_price = dt_price if dt_price is not None else (bn_mid or 0.0)
    if not math.isfinite(entry_price) or entry_price <= 0:
        raise ValueError(f'No valid live price available for {norm_pair}')

    dual_synced = bool(
        dt_price
        and bn_micro
        and dt_ts is not None
        and abs(now_ts - dt_ts) <= 3.5
    )

    bn_series = _build_series(binance_books, binance_ticks)
    dt_series = _PriceSeries([(t.event_time.timestamp(), t.price) for t in detrade_ticks if t.price > 0])

    # Strictly single-venue returns so static USDT/USD basis never leaks into d15/d30
    use_binance_primary = bool(bn_micro and (len(bn_series) >= 3 or len(binance_bars) >= 4))
    if use_binance_primary:
        ref_now = bn_micro
        primary_series = bn_series
        primary_bars = binance_bars
    else:
        ref_now = dt_price if (dt_price and dt_price > 0) else entry_price
        primary_series = dt_series
        primary_bars = detrade_bars

    # Exact telescoping Cross-Exchange Lead-Lag (only when BOTH venues cover window_start — zero cold-start phantom lead)
    relative_lead_bps = 0.0
    if bn_micro and dt_price and len(bn_series) > 0 and len(dt_series) > 0:
        anchor_dt = dt_ts if dt_ts is not None else now_ts
        if abs(now_ts - anchor_dt) <= 4.0:
            window_start = anchor_dt - 3.0
            if bn_series.has_coverage(window_start, binance_bars) and dt_series.has_coverage(window_start, detrade_bars):
                bn_start = bn_series.price_at(window_start, binance_bars, bn_micro)
                dt_start = dt_series.price_at(window_start, detrade_bars, dt_price)
                if bn_start > 0 and dt_start > 0:
                    bn_ret_bps = (bn_micro - bn_start) / bn_start * 10000.0
                    dt_ret_bps = (dt_price - dt_start) / dt_start * 10000.0
                    relative_lead_bps = round(bn_ret_bps - dt_ret_bps, 3)

    basis_dislocation_bps = _compute_basis_dislocation_bps(
        bn_micro, dt_price, dt_ts, now_ts, bn_series, detrade_ticks
    )

    obi_l5 = calculate_obi_l5(binance_depth, binance_book) if binance_book else 0.0
    flow_ticks = binance_ticks or detrade_ticks
    tfi_5s_raw, _, _ = calculate_tfi(flow_ticks, now_dt, lookback_seconds=5.0)
    tfi_2s_raw, _, _ = calculate_tfi(flow_ticks, now_dt, lookback_seconds=2.0)
    tfi_5s = float(tfi_5s_raw) if tfi_5s_raw is not None else 0.0
    tfi_2s = float(tfi_2s_raw) if tfi_2s_raw is not None else tfi_5s

    assert ref_now is not None
    p_2s = primary_series.price_at(now_ts - 2.0, primary_bars, ref_now)
    p_5s = primary_series.price_at(now_ts - 5.0, primary_bars, ref_now)
    p_15s = primary_series.price_at(now_ts - 15.0, primary_bars, p_5s)
    p_30s = primary_series.price_at(now_ts - 30.0, primary_bars, p_15s)

    d2_bps = ((ref_now - p_2s) / p_2s * 10000.0) if p_2s > 0 else 0.0
    d5_bps = ((ref_now - p_5s) / p_5s * 10000.0) if p_5s > 0 else 0.0
    d15_bps = ((ref_now - p_15s) / p_15s * 10000.0) if p_15s > 0 else 0.0
    d30_bps = ((ref_now - p_30s) / p_30s * 10000.0) if p_30s > 0 else 0.0

    # 3-minute return (strictly single-venue so static USDT/USD basis never leaks into d180)
    d180_bps = 0.0
    if primary_bars and len(primary_bars) >= 36:
        p_180 = primary_bars[-36].close
        if p_180 > 0:
            d180_bps = ((ref_now - p_180) / p_180 * 10000.0)
    elif use_binance_primary and binance_candles and len(binance_candles) >= 4:
        p_180 = binance_candles[-4].close
        if p_180 > 0:
            d180_bps = ((ref_now - p_180) / p_180 * 10000.0)

    # Bounce-free Fractal Efficiency + 10s Wick Rejection Range Position
    recent_10s = primary_series.prices_since(now_ts - 10.0)
    range_pos_10s = 0.5
    range_10s_bps = 0.0
    if len(recent_10s) >= 3:
        path = sum(abs(recent_10s[i] - recent_10s[i - 1]) for i in range(1, len(recent_10s)))
        net = abs(recent_10s[-1] - recent_10s[0])
        fractal_eff = round(net / path, 3) if path > 0 else 0.5
        hi_10 = max(recent_10s)
        lo_10 = min(recent_10s)
        span_10 = hi_10 - lo_10
        if span_10 > 0 and lo_10 > 0:
            range_10s_bps = round(span_10 / lo_10 * 10000.0, 3)
            range_pos_10s = round(max(0.0, min(1.0, (recent_10s[-1] - lo_10) / span_10)), 3)
    elif len(primary_bars) >= 3:
        b3 = primary_bars[-3:]
        path = sum(b.range for b in b3)
        net = abs(b3[-1].close - b3[0].open)
        fractal_eff = round(min(1.0, net / path), 3) if path > 0 else 0.5
        hi_10 = max(b.high for b in b3)
        lo_10 = min(b.low for b in b3)
        if hi_10 > lo_10 > 0:
            range_10s_bps = round((hi_10 - lo_10) / lo_10 * 10000.0, 3)
            range_pos_10s = round(max(0.0, min(1.0, (b3[-1].close - lo_10) / (hi_10 - lo_10))), 3)
    else:
        fractal_eff = 0.5

    # Fast 5s EMA trend (strictly independent of 1m macro)
    ema_trend = 'NEUTRAL'
    ema_bars = detrade_bars if len(detrade_bars) >= 9 else binance_bars
    if ema_bars and len(ema_bars) >= 9:
        closes = [b.close for b in ema_bars[-21:]]
        fast = _ema(closes, 6)
        slow = _ema(closes, 18)
        if fast > slow * 1.00006:
            ema_trend = 'BULLISH'
        elif fast < slow * 0.99994:
            ema_trend = 'BEARISH'

    # 1-Minute Macro Candle Context (EMA-9 vs EMA-21 + RSI-14)
    macro_1m_bias = 'NEUTRAL'
    macro_rsi_14 = 50.0
    if binance_candles and len(binance_candles) >= 22:
        c_closes = [c.close for c in binance_candles[-35:]]
        ema9 = _ema(c_closes, 9)
        ema21 = _ema(c_closes, 21)
        try:
            macro_rsi_14 = round(_rsi(c_closes, 14), 1)
        except ValueError:
            macro_rsi_14 = 50.0
        if ema9 > ema21 * 1.00015 and c_closes[-1] >= ema9:
            macro_1m_bias = 'BULLISH'
        elif ema9 < ema21 * 0.99985 and c_closes[-1] <= ema9:
            macro_1m_bias = 'BEARISH'

    bars_for_vol = detrade_bars if len(detrade_bars) >= 6 else binance_bars
    series_for_vol = dt_series if len(dt_series) >= 6 else primary_series
    vol_cur_price = dt_price if (dt_price and len(dt_series) >= 6) else ref_now
    r15 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 15, entry_price)
    r30 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 30, entry_price)
    r60 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 60, entry_price)
    range_15s_bps, _ = _window_range_and_pos(series_for_vol, bars_for_vol, now_ts, 15.0, vol_cur_price)
    range_30s_bps, range_pos_30s = _window_range_and_pos(series_for_vol, bars_for_vol, now_ts, 30.0, vol_cur_price)
    range_60s_bps, range_pos_60s = _window_range_and_pos(series_for_vol, bars_for_vol, now_ts, 60.0, vol_cur_price)

    comp_obi: float | None = None
    ext_obi: float | None = None
    ext_venues = 0
    comp_includes_bn = False
    fut_lead_bps = 0.0
    venue_agreement = 0.0
    fresh_venues = 1 if bn_mid is not None else 0
    total_venues = 6
    if composite_book is not None and composite_book.fresh_venue_count > 0:
        comp_obi = round(float(composite_book.composite_obi), 4)
        ext_raw = getattr(composite_book, 'external_obi', None)
        ext_obi = round(float(ext_raw), 4) if (ext_raw is not None and math.isfinite(ext_raw)) else None
        ext_venues = int(getattr(composite_book, 'external_venue_count', 0) or 0)
        comp_includes_bn = bool(
            getattr(composite_book, 'includes_binance_spot', False)
            or ('binance_spot' in (getattr(composite_book, 'fresh_venues', ()) or ()))
        )
        fut_lead_bps = round(float(composite_book.futures_lead_bps), 3)
        venue_agreement = round(float(composite_book.venue_agreement), 3)
        fresh_venues = int(composite_book.fresh_venue_count)
        total_venues = int(composite_book.total_venue_count)

    has_live_range = bool(len(series_for_vol) >= 3 or len(bars_for_vol) >= 2)

    return SpreadFeatures(
        game_market=norm_pair,
        binance_symbol=spec.binance_symbol,
        entry_price=entry_price,
        binance_mid=bn_mid,
        binance_microprice=bn_micro,
        detrade_price=dt_price,
        relative_lead_bps=relative_lead_bps,
        obi_l5=round(obi_l5, 4),
        tfi_5s=round(tfi_5s, 4),
        delta_2s_bps=round(d2_bps, 3),
        delta_5s_bps=round(d5_bps, 3),
        delta_15s_bps=round(d15_bps, 3),
        delta_30s_bps=round(d30_bps, 3),
        fractal_efficiency=fractal_eff,
        ema_trend=ema_trend,
        realized_15s_move=r15,
        realized_30s_move=r30,
        realized_60s_move=r60,
        crowd_up_ratio=spread_odds_registry.get_up_ratio(norm_pair),
        tfi_2s=round(tfi_2s, 4),
        basis_dislocation_bps=basis_dislocation_bps,
        range_pos_10s=range_pos_10s,
        range_10s_bps=range_10s_bps,
        macro_1m_bias=macro_1m_bias,
        macro_rsi_14=macro_rsi_14,
        dual_feed_synced=dual_synced,
        range_15s_bps=range_15s_bps,
        range_30s_bps=range_30s_bps,
        delta_180s_bps=round(d180_bps, 3),
        range_60s_bps=range_60s_bps,
        range_pos_30s=range_pos_30s,
        range_pos_60s=range_pos_60s,
        composite_obi=comp_obi,
        futures_lead_bps=fut_lead_bps,
        venue_agreement=venue_agreement,
        fresh_venue_count=fresh_venues,
        total_venue_count=total_venues,
        external_obi=ext_obi,
        external_venue_count=ext_venues,
        composite_includes_binance=comp_includes_bn,
        has_live_range_sample=has_live_range,
    )


def _detect_armed_setup(
    features: SpreadFeatures,
    eff_obi: float,
    stretch_15: float,
    stretch_30: float,
    spoof_bull: bool,
    spoof_bear: bool,
    preferred_opt: SpreadContractOption | None,
    macro_opt: SpreadContractOption | None,
    *,
    vol_30: float = 2.5,
    strong_uptrend: bool = False,
    strong_downtrend: bool = False,
) -> tuple[str | None, str | None, int | None, float | None]:
    """Identify a Stage-1 'GET READY' setup that is 75%-95% formed and may trigger within 5s-18s.

    Respects active multi-timeframe trends so we never pre-alert DOWN during a strong uptrend
    that is still accelerating upward (or UP during an active downtrend).
    """
    opt_std = preferred_opt
    opt_mac = macro_opt or preferred_opt
    macro_stretch_180 = max(16.0, 2.5 * vol_30)
    macro_rng_60 = max(9.0, 1.3 * vol_30)
    chase_5_arm = max(1.8, 0.40 * vol_30)

    # 1. Strong order-book wall stacking cleanly with flow (prioritized & trend-respecting!)
    if (
        eff_obi >= 0.42
        and not spoof_bull
        and not strong_downtrend
        and -max(0.25, 0.12 * vol_30) <= features.delta_5s_bps <= chase_5_arm
        and features.tfi_5s >= 0.15
    ):
        return (
            'UP',
            f'Buyer order-book wall stacking (OBI {eff_obi:+.2f}) — waiting for confirmation',
            opt_std.delay_seconds if opt_std else None,
            opt_std.odds_for_direction('UP') if opt_std else None,
        )
    if (
        eff_obi <= -0.42
        and not spoof_bear
        and not strong_uptrend
        and -chase_5_arm <= features.delta_5s_bps <= max(0.25, 0.12 * vol_30)
        and features.tfi_5s <= -0.15
    ):
        return (
            'DOWN',
            f'Seller order-book wall stacking (OBI {eff_obi:+.2f}) — waiting for confirmation',
            opt_std.delay_seconds if opt_std else None,
            opt_std.odds_for_direction('DOWN') if opt_std else None,
        )

    # 2. Volatility-adaptive exhaustion stretch (only when NOT fighting an accelerating strong trend)
    if (
        not strong_uptrend
        and features.delta_2s_bps <= max(0.25, 0.08 * vol_30)
        and (features.delta_30s_bps >= stretch_30 * 0.85 or features.delta_15s_bps >= stretch_15 * 0.88)
        and eff_obi <= -0.12
    ):
        peak = max(features.delta_15s_bps, features.delta_30s_bps)
        o = opt_mac if features.delta_180s_bps >= macro_stretch_180 * 0.7 else opt_std
        return (
            'DOWN',
            f'Price stretched +{peak:.1f} bps — waiting for seller reversal flow',
            o.delay_seconds if o else None,
            o.odds_for_direction('DOWN') if o else None,
        )
    if (
        not strong_downtrend
        and features.delta_2s_bps >= -max(0.25, 0.08 * vol_30)
        and (features.delta_30s_bps <= -stretch_30 * 0.85 or features.delta_15s_bps <= -stretch_15 * 0.88)
        and eff_obi >= 0.12
    ):
        drop = min(features.delta_15s_bps, features.delta_30s_bps)
        o = opt_mac if features.delta_180s_bps <= -macro_stretch_180 * 0.7 else opt_std
        return (
            'UP',
            f'Price dropped {drop:.1f} bps — waiting for buyer reversal flow',
            o.delay_seconds if o else None,
            o.odds_for_direction('UP') if o else None,
        )

    # 3. Macro 3m overextension nearing 60s range edge (volatility-adaptive, never blind into strong trend)
    if abs(features.delta_180s_bps) >= macro_stretch_180 and features.range_60s_bps >= macro_rng_60:
        if (
            not strong_uptrend
            and features.delta_180s_bps >= macro_stretch_180
            and features.range_pos_60s >= 0.82
            and eff_obi <= 0.0
            and features.delta_2s_bps <= 0.25
        ):
            return (
                'DOWN',
                f'3m rally +{features.delta_180s_bps:.1f} bps nearing 60s high ({features.range_pos_60s*100:.0f}%)',
                opt_mac.delay_seconds if opt_mac else None,
                opt_mac.odds_for_direction('DOWN') if opt_mac else None,
            )
        if (
            not strong_downtrend
            and features.delta_180s_bps <= -macro_stretch_180
            and features.range_pos_60s <= 0.18
            and eff_obi >= 0.0
            and features.delta_2s_bps >= -0.25
        ):
            return (
                'UP',
                f'3m selloff {features.delta_180s_bps:.1f} bps nearing 60s low ({features.range_pos_60s*100:.0f}%)',
                opt_mac.delay_seconds if opt_mac else None,
                opt_mac.odds_for_direction('UP') if opt_mac else None,
            )

    # 4. Range-extreme approaching trigger (only in non-trending markets)
    if features.range_60s_bps >= max(10.0, 1.5 * vol_30):
        if (
            not strong_uptrend
            and features.range_pos_60s >= 0.86
            and features.delta_180s_bps <= max(10.0, 1.2 * vol_30)
            and eff_obi <= -0.10
            and features.delta_2s_bps <= 0.20
        ):
            return (
                'DOWN',
                f'Approaching 60s range top ({features.range_pos_60s*100:.0f}% of {features.range_60s_bps:.1f} bps swing)',
                opt_std.delay_seconds if opt_std else None,
                opt_std.odds_for_direction('DOWN') if opt_std else None,
            )
        if (
            not strong_downtrend
            and features.range_pos_60s <= 0.14
            and features.delta_180s_bps >= -max(10.0, 1.2 * vol_30)
            and eff_obi >= 0.10
            and features.delta_2s_bps >= -0.20
        ):
            return (
                'UP',
                f'Approaching 60s range bottom ({features.range_pos_60s*100:.0f}% of {features.range_60s_bps:.1f} bps swing)',
                opt_std.delay_seconds if opt_std else None,
                opt_std.odds_for_direction('UP') if opt_std else None,
            )

    return None, None, None, None


def evaluate_spread_signal(
    features: SpreadFeatures,
    options: Sequence[SpreadContractOption] | None = None,
    *,
    min_score: int = 4,
    min_margin: int = 2,
    min_move_to_spread: float = 1.20,
    min_payout_pct: float | None = None,
) -> SpreadDecision:
    cfg = get_settings()
    eff_min_payout = float(cfg.high_low_min_payout_pct if min_payout_pct is None else min_payout_pct)

    # Guard non-finite inputs cleanly
    numeric_checks = (
        features.entry_price,
        features.obi_l5,
        features.tfi_5s,
        features.tfi_2s,
        features.delta_2s_bps,
        features.delta_5s_bps,
        features.delta_15s_bps,
        features.delta_30s_bps,
        features.delta_180s_bps,
        features.relative_lead_bps,
        features.basis_dislocation_bps,
        features.futures_lead_bps,
    )
    if not all(math.isfinite(float(v)) for v in numeric_checks) or features.entry_price <= 0:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='UNAVAILABLE',
            bull_score=0,
            bear_score=0,
            margin=0,
            confidence_pct=50,
            regime_label='Invalid Tick',
            reason=f'Non-finite live market reading detected for {features.game_market}; skipping.',
            selected_option=None,
            entry_price=0.0,
            target_price=None,
            move_to_spread_ratio=0.0,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Skip & Scan Again',
        )

    avail_options = list(options) if options is not None else spread_odds_registry.get_options_for_pair(features.game_market)
    if not avail_options:
        closed_msg = spread_odds_registry.format_closed_reason(
            features.game_market,
            tz_offset_hours=cfg.display_timezone_offset_hours,
            tz_label=cfg.display_timezone_label,
        )
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='MARKET_CLOSED',
            bull_score=0,
            bear_score=0,
            margin=0,
            confidence_pct=50,
            regime_label='Market Closed',
            reason=closed_msg,
            selected_option=None,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=0.0,
            stake_tier='DEFENSIVE',
            stake_recommendation='🔒 Market Closed',
        )

    is_zero_spread_mode = all(o.spread <= 0.0 for o in avail_options)

    # Filter out predatory low-payout zero-spread contracts (<75%, e.g. +30%–+65% traps)
    if is_zero_spread_mode:
        viable_options = [
            o for o in avail_options
            if o.high_odds_pct >= eff_min_payout or o.low_odds_pct >= eff_min_payout
        ]
        if not viable_options:
            top_pay = max(max(o.high_odds_pct, o.low_odds_pct) for o in avail_options)
            return SpreadDecision(
                direction=SignalDirection.NO_TRADE,
                quality='PAYOUT_TOO_LOW',
                bull_score=0,
                bear_score=0,
                margin=0,
                confidence_pct=50,
                regime_label='Payout Protection',
                reason=(
                    f'{features.game_market} High Low payout dropped to +{top_pay:.0f}% '
                    f'(below our +{eff_min_payout:.0f}% minimum edge threshold).'
                ),
                selected_option=avail_options[0],
                entry_price=features.entry_price,
                target_price=None,
                move_to_spread_ratio=0.0,
                stake_tier='DEFENSIVE',
                stake_recommendation='🛡️ Payout Too Low',
            )
        avail_options = viable_options

    ref_opt = next((o for o in avail_options if o.delay_seconds == 30), avail_options[0])
    macro_opt = next(
        (o for o in avail_options if o.delay_seconds >= 120 and max(o.high_odds_pct, o.low_odds_pct) >= 80.0),
        None,
    )
    preferred_opt = max(
        [o for o in avail_options if not (o.delay_seconds == 60 and max(o.high_odds_pct, o.low_odds_pct) < 80.0)]
        or avail_options,
        key=lambda o: (max(o.high_odds_pct, o.low_odds_pct), 1 if o.delay_seconds == 30 else 0),
    )

    ref_spread_bps = (ref_opt.spread / features.entry_price * 10000.0) if (not is_zero_spread_mode and features.entry_price > 0) else 0.75
    typ_30_bps = (features.realized_30s_move / features.entry_price * 10000.0) if features.entry_price > 0 else 1.5

    # Multi-exchange composite order-book fusion (no Binance Spot double-counting)
    # & uncontaminated single-exchange spoof-wall detection using non-Binance venues.
    has_composite = (
        features.composite_obi is not None
        and math.isfinite(features.composite_obi)
        and features.fresh_venue_count >= 2
    )
    if has_composite:
        assert features.composite_obi is not None
        if features.composite_includes_binance:
            eff_obi = max(-1.0, min(1.0, float(features.composite_obi)))
        else:
            eff_obi = max(-1.0, min(1.0, 0.72 * float(features.composite_obi) + 0.28 * float(features.obi_l5)))
        if (
            features.external_obi is not None
            and math.isfinite(features.external_obi)
            and features.external_venue_count >= 1
        ):
            ext_ref_obi = float(features.external_obi)
        else:
            ext_ref_obi = float(features.composite_obi)
        spoof_bull = features.obi_l5 >= 0.35 and ext_ref_obi <= -0.10
        spoof_bear = features.obi_l5 <= -0.35 and ext_ref_obi >= 0.10
    else:
        eff_obi = float(features.obi_l5)
        spoof_bull = False
        spoof_bear = False

    bull = 0
    bear = 0
    reasons: list[str] = []
    regime = 'Order-Book Launch'
    is_reversal = False
    is_macro_reversal = False
    is_fast_burst = False

    crowd_pct: float | None = None
    if features.crowd_up_ratio is not None and math.isfinite(features.crowd_up_ratio):
        raw_ratio = float(features.crowd_up_ratio)
        # Convert strictly fractional ratios (0 < r < 1) so 1.0 (= 1%) never flips into 100%.
        norm_ratio = raw_ratio * 100.0 if (0.0 < raw_ratio < 1.0) else raw_ratio
        # Ignore degenerate empty-pool / single-bet extremes (e.g. live 0.0% / 100.0% from DeTrade)
        # so zero open bets never penalize real order-book signals by -2 points.
        if 5.0 <= norm_ratio <= 95.0:
            crowd_pct = norm_ratio

    # Dynamic volatility scaling (no low-vol 10 bps ceiling — adapts from 1 bps nights to 20+ bps sessions)
    vol_30 = max(2.2, typ_30_bps)
    high_vol_regime = (features.range_60s_bps >= max(9.0, 4.0 * ref_spread_bps)) or (typ_30_bps >= 8.0)

    # Flash-crash / liquidation storm pause guard (human +2s-3s click lag is a lottery during cascades)
    if is_zero_spread_mode and (
        typ_30_bps >= 28.0
        or features.range_60s_bps >= 85.0
        or abs(features.delta_15s_bps) >= 45.0
    ):
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='EXTREME_VOL',
            bull_score=0,
            bear_score=0,
            margin=0,
            confidence_pct=50,
            regime_label='Volatility Pause',
            reason=(
                f'{features.game_market} is experiencing an extreme volatility spike '
                f'({max(typ_30_bps, features.range_60s_bps * 0.5):.1f} bps); waiting for calmer flow.'
            ),
            selected_option=preferred_opt,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=typ_30_bps,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Pause & Scan Again Shortly',
        )

    if is_zero_spread_mode:
        # Volatility-relative stretch threshold (calm ~4.2 bps; active 15 bps session -> 28.5 bps)
        stretch_30 = max(3.5, 1.9 * vol_30)
        stretch_15 = stretch_30 * 0.80
    else:
        stretch_30 = max(3.5, 3.0 * ref_spread_bps)
        stretch_15 = stretch_30 * 0.85

    # Multi-timeframe trend detector — stops firing DOWN into an active uptrend (and UP into downtrends!)
    uptrend_macro = features.macro_1m_bias == 'BULLISH'
    downtrend_macro = features.macro_1m_bias == 'BEARISH'
    uptrend_fast = features.ema_trend == 'BULLISH'
    downtrend_fast = features.ema_trend == 'BEARISH'
    straight_rally = (
        features.delta_30s_bps >= 0.90 * vol_30
        and features.delta_15s_bps > 0.0
        and features.delta_5s_bps > 0.0
        and features.fractal_efficiency >= 0.55
    )
    straight_drop = (
        features.delta_30s_bps <= -0.90 * vol_30
        and features.delta_15s_bps < 0.0
        and features.delta_5s_bps < 0.0
        and features.fractal_efficiency >= 0.55
    )
    strong_uptrend = bool(
        (uptrend_macro and uptrend_fast)
        or (uptrend_macro and features.delta_180s_bps >= max(10.0, 1.5 * vol_30) and features.delta_30s_bps > 0.0)
        or (uptrend_fast and straight_rally)
        or (features.delta_30s_bps >= 1.20 * vol_30 and features.delta_5s_bps > 0.0 and features.delta_2s_bps > 0.0)
    )
    strong_downtrend = bool(
        (downtrend_macro and downtrend_fast)
        or (downtrend_macro and features.delta_180s_bps <= -max(10.0, 1.5 * vol_30) and features.delta_30s_bps < 0.0)
        or (downtrend_fast and straight_drop)
        or (features.delta_30s_bps <= -1.20 * vol_30 and features.delta_5s_bps < 0.0 and features.delta_2s_bps < 0.0)
    )
    uptrend_bias = strong_uptrend or (uptrend_macro and not downtrend_fast) or (uptrend_fast and not downtrend_macro and features.delta_30s_bps >= 0.0)
    downtrend_bias = strong_downtrend or (downtrend_macro and not uptrend_fast) or (downtrend_fast and not uptrend_macro and features.delta_30s_bps <= 0.0)

    tfi2 = features.tfi_2s
    has_live_book = features.binance_mid is not None or has_composite
    pump_stretched = (features.delta_30s_bps >= stretch_30) or (features.delta_15s_bps >= stretch_15)
    dump_stretched = (features.delta_30s_bps <= -stretch_30) or (features.delta_15s_bps <= -stretch_15)

    # Combined institutional lead metric (cross-exchange lead + basis dislocation + USDT-M futures lead)
    lead_metric = features.relative_lead_bps
    if abs(features.basis_dislocation_bps) > 0:
        if features.relative_lead_bps > 0 and features.basis_dislocation_bps > 0:
            lead_metric = max(
                features.relative_lead_bps,
                0.6 * features.relative_lead_bps + 0.6 * features.basis_dislocation_bps,
            )
        elif features.relative_lead_bps < 0 and features.basis_dislocation_bps < 0:
            lead_metric = min(
                features.relative_lead_bps,
                0.6 * features.relative_lead_bps + 0.6 * features.basis_dislocation_bps,
            )
    if abs(features.futures_lead_bps) >= 0.35:
        if lead_metric >= 0 and features.futures_lead_bps > 0:
            lead_metric = max(lead_metric, 0.55 * lead_metric + 0.75 * features.futures_lead_bps)
        elif lead_metric <= 0 and features.futures_lead_bps < 0:
            lead_metric = min(lead_metric, 0.55 * lead_metric + 0.75 * features.futures_lead_bps)

    # Active reversal proof in zero-spread mode:
    # NEVER fade a move that is still pushing upward/downward; require genuine depth wall + taker turn.
    blowoff_up = (
        features.delta_30s_bps >= max(10.0, 2.6 * vol_30)
        or features.delta_180s_bps >= max(28.0, 3.2 * vol_30)
    )
    blowoff_dn = (
        features.delta_30s_bps <= -max(10.0, 2.6 * vol_30)
        or features.delta_180s_bps <= -max(28.0, 3.2 * vol_30)
    )
    turn_min_bps = max(0.35, 0.12 * vol_30)
    rev_down_trend_ok = (
        (not strong_uptrend)
        or (blowoff_up and eff_obi <= -0.42 and tfi2 <= -0.30 and features.delta_2s_bps <= -turn_min_bps)
    )
    rev_up_trend_ok = (
        (not strong_downtrend)
        or (blowoff_dn and eff_obi >= 0.42 and tfi2 >= 0.30 and features.delta_2s_bps >= turn_min_bps)
    )

    # -------------------------------------------------------------------------
    # MODE 1A: MULTI-EXCHANGE EXHAUSTION REVERSAL / SUPPORT BOUNCE
    # In zero-spread mode, requires strong absorption (|eff_obi| >= 0.35) + opposite taker flow
    # (|tfi2| >= 0.20) + price no longer accelerating against us + trend permission.
    # -------------------------------------------------------------------------
    if is_zero_spread_mode:
        pump_exhaustion_flip = (
            pump_stretched
            and not spoof_bear
            and rev_down_trend_ok
            and features.delta_2s_bps <= 0.0
            and (
                (has_live_book and eff_obi <= -0.35 and tfi2 <= -0.20)
                or (not has_live_book and tfi2 <= -0.35 and features.delta_2s_bps <= -turn_min_bps)
            )
        )
        dump_exhaustion_flip = (
            dump_stretched
            and not spoof_bull
            and rev_up_trend_ok
            and features.delta_2s_bps >= 0.0
            and (
                (has_live_book and eff_obi >= 0.35 and tfi2 >= 0.20)
                or (not has_live_book and tfi2 >= 0.35 and features.delta_2s_bps >= turn_min_bps)
            )
        )
    else:
        pump_exhaustion_flip = pump_stretched and not spoof_bear and (
            eff_obi <= -0.20
            or (not has_live_book and tfi2 <= -0.30 and features.delta_2s_bps <= -0.25)
        )
        dump_exhaustion_flip = dump_stretched and not spoof_bull and (
            eff_obi >= 0.20
            or (not has_live_book and tfi2 >= 0.30 and features.delta_2s_bps >= 0.25)
        )

    # -------------------------------------------------------------------------
    # MODE 1B: MACRO 3m OVEREXTENSION REVERSAL (Volatility-adaptive, Zero-Spread High Low only)
    # Requires >= max(18, 2.8 * vol_30) stretch + real absorption (|eff_obi| >= 0.35) + taker turn.
    # -------------------------------------------------------------------------
    macro_thr_180 = max(18.0, 2.8 * vol_30)
    macro_rng_60 = max(10.0, 1.4 * vol_30)
    macro_top_confirm = (
        features.delta_2s_bps <= 0.0
        and rev_down_trend_ok
        and (
            (has_live_book and not spoof_bear and eff_obi <= -0.35 and tfi2 <= -0.20)
            or (not has_live_book and tfi2 <= -0.35 and features.delta_2s_bps <= -max(0.50, turn_min_bps))
        )
    )
    macro_bot_confirm = (
        features.delta_2s_bps >= 0.0
        and rev_up_trend_ok
        and (
            (has_live_book and not spoof_bull and eff_obi >= 0.35 and tfi2 >= 0.20)
            or (not has_live_book and tfi2 >= 0.35 and features.delta_2s_bps >= max(0.50, turn_min_bps))
        )
    )
    macro_top_fade = (
        is_zero_spread_mode
        and features.delta_180s_bps >= macro_thr_180
        and features.range_60s_bps >= macro_rng_60
        and features.range_pos_60s >= 0.85
        and macro_top_confirm
    )
    macro_bot_bounce = (
        is_zero_spread_mode
        and features.delta_180s_bps <= -macro_thr_180
        and features.range_60s_bps >= macro_rng_60
        and features.range_pos_60s <= 0.15
        and macro_bot_confirm
    )

    # -------------------------------------------------------------------------
    # MODE 1C: VOLATILE 60s RANGE-EXTREME 5s SPIKE SNAPBACK (never fades active trends!)
    # Scaled to live volatility so routine 3 bps wiggles in a 17 bps storm never fire fades.
    # -------------------------------------------------------------------------
    if is_zero_spread_mode:
        vol_range_ready = features.range_60s_bps >= max(10.0, 1.5 * vol_30)
        spike_5_thr = max(3.0, 0.65 * vol_30)
        vol_top_trend_ok = (not strong_uptrend) and (features.delta_180s_bps <= max(10.0, 1.2 * vol_30))
        vol_bot_trend_ok = (not strong_downtrend) and (features.delta_180s_bps >= -max(10.0, 1.2 * vol_30))
        vol_top_book_ok = (
            has_live_book and not spoof_bear and eff_obi <= -0.35 and tfi2 <= -0.20 and features.delta_2s_bps <= 0.0
        )
        vol_bot_book_ok = (
            has_live_book and not spoof_bull and eff_obi >= 0.35 and tfi2 >= 0.20 and features.delta_2s_bps >= 0.0
        )
    else:
        vol_range_ready = features.range_60s_bps >= max(10.0, 4.5 * ref_spread_bps)
        spike_5_thr = 3.0
        vol_top_trend_ok = (features.delta_180s_bps <= 10.0) or (has_live_book and eff_obi <= -0.25)
        vol_bot_trend_ok = (features.delta_180s_bps >= -10.0) or (has_live_book and eff_obi >= 0.25)
        vol_top_book_ok = not has_live_book or eff_obi <= 0.05
        vol_bot_book_ok = not has_live_book or eff_obi >= -0.05

    vol_top_fade = (
        vol_range_ready
        and features.range_pos_60s >= 0.88
        and features.delta_5s_bps >= spike_5_thr
        and vol_top_trend_ok
        and vol_top_book_ok
    )
    vol_bot_bounce = (
        vol_range_ready
        and features.range_pos_60s <= 0.12
        and features.delta_5s_bps <= -spike_5_thr
        and vol_bot_trend_ok
        and vol_bot_book_ok
    )

    multi_aligned = has_composite and features.fresh_venue_count >= 3 and features.venue_agreement >= 0.75

    if pump_exhaustion_flip:
        is_reversal = True
        is_macro_reversal = features.delta_180s_bps >= 10.0 or features.macro_rsi_14 >= 68.0
        regime = 'Exhaustion Reversal'
        bear += 4
        reasons.append(f'stretched +{max(features.delta_15s_bps, features.delta_30s_bps):.1f} bps spike exhausting')
        if eff_obi <= -0.45:
            bear += 2
            reasons.append(f'heavy seller depth absorbing top (OBI {eff_obi:+.2f})')
        elif eff_obi <= -0.30:
            bear += 1
            reasons.append(f'seller depth absorbing top (OBI {eff_obi:+.2f})')
        if tfi2 <= -0.20 or features.tfi_5s <= -0.15:
            bear += 2
            reasons.append('aggressive reversal selling')
        if lead_metric <= -0.35:
            bear += 1
            reasons.append('futures/exchange lead turning lower')
        if multi_aligned and (features.composite_obi or 0.0) <= -0.15:
            bear += 1
            reasons.append(f'{features.fresh_venue_count} exchange books aligned')
        if (crowd_pct is not None and crowd_pct >= 70.0) or features.macro_rsi_14 >= 68.0:
            bear += 1
    elif dump_exhaustion_flip:
        is_reversal = True
        is_macro_reversal = features.delta_180s_bps <= -10.0 or features.macro_rsi_14 <= 32.0
        regime = 'Support Bounce'
        bull += 4
        reasons.append(f'oversold {min(features.delta_15s_bps, features.delta_30s_bps):.1f} bps drop bouncing')
        if eff_obi >= 0.45:
            bull += 2
            reasons.append(f'heavy buyer depth absorbing bottom (OBI {eff_obi:+.2f})')
        elif eff_obi >= 0.30:
            bull += 1
            reasons.append(f'buyer depth absorbing bottom (OBI {eff_obi:+.2f})')
        if tfi2 >= 0.20 or features.tfi_5s >= 0.15:
            bull += 2
            reasons.append('aggressive reversal buying')
        if lead_metric >= 0.35:
            bull += 1
            reasons.append('futures/exchange lead bouncing higher')
        if multi_aligned and (features.composite_obi or 0.0) >= 0.15:
            bull += 1
            reasons.append(f'{features.fresh_venue_count} exchange books aligned')
        if (crowd_pct is not None and crowd_pct <= 30.0) or features.macro_rsi_14 <= 32.0:
            bull += 1
    elif macro_top_fade:
        is_reversal = True
        is_macro_reversal = True
        regime = 'Macro 3m Reversal'
        bear += 4
        reasons.append(f'3m overextension +{features.delta_180s_bps:.1f} bps at 60s high')
        if eff_obi <= -0.45:
            bear += 2
            reasons.append(f'heavy composite sellers capping peak (OBI {eff_obi:+.2f})')
        elif eff_obi <= -0.30:
            bear += 1
            reasons.append(f'composite sellers capping peak (OBI {eff_obi:+.2f})')
        if tfi2 <= -0.15 or features.delta_2s_bps <= -0.20:
            bear += 1
        if features.delta_180s_bps >= 26.0 or features.macro_rsi_14 >= 70.0:
            bear += 1
        if crowd_pct is not None and crowd_pct >= 72.0:
            bear += 1
    elif macro_bot_bounce:
        is_reversal = True
        is_macro_reversal = True
        regime = 'Macro 3m Bounce'
        bull += 4
        reasons.append(f'3m oversold drop {features.delta_180s_bps:.1f} bps at 60s low')
        if eff_obi >= 0.45:
            bull += 2
            reasons.append(f'heavy composite buyers defending low (OBI {eff_obi:+.2f})')
        elif eff_obi >= 0.30:
            bull += 1
            reasons.append(f'composite buyers defending low (OBI {eff_obi:+.2f})')
        if tfi2 >= 0.15 or features.delta_2s_bps >= 0.20:
            bull += 1
        if features.delta_180s_bps <= -26.0 or features.macro_rsi_14 <= 30.0:
            bull += 1
        if crowd_pct is not None and crowd_pct <= 28.0:
            bull += 1
    elif vol_top_fade:
        is_reversal = True
        regime = 'Range-Top Reversal'
        bear += 4
        reasons.append(f'60s range top ({features.range_pos_60s*100:.0f}% of {features.range_60s_bps:.1f} bps swing)')
        if eff_obi <= -0.45:
            bear += 2
            reasons.append(f'heavy seller depth capping high (OBI {eff_obi:+.2f})')
        elif eff_obi <= -0.28:
            bear += 1
            reasons.append(f'seller depth capping high (OBI {eff_obi:+.2f})')
        if features.delta_5s_bps >= 4.0 or features.delta_15s_bps >= 6.0:
            bear += 1
            reasons.append('fast spike overextension fading')
        if tfi2 <= -0.15 or features.delta_2s_bps < 0:
            bear += 1
    elif vol_bot_bounce:
        is_reversal = True
        regime = 'Range-Bottom Bounce'
        bull += 4
        reasons.append(f'60s range bottom ({features.range_pos_60s*100:.0f}% of {features.range_60s_bps:.1f} bps swing)')
        if eff_obi >= 0.45:
            bull += 2
            reasons.append(f'heavy buyer depth absorbing low (OBI {eff_obi:+.2f})')
        elif eff_obi >= 0.28:
            bull += 1
            reasons.append(f'buyer depth absorbing low (OBI {eff_obi:+.2f})')
        if features.delta_5s_bps <= -4.0 or features.delta_15s_bps <= -6.0:
            bull += 1
            reasons.append('fast drop oversold snapback')
        if tfi2 >= 0.15 or features.delta_2s_bps > 0:
            bull += 1
    else:
        # -------------------------------------------------------------------------
        # MODE 2: MULTI-EXCHANGE TREND-AWARE ORDER-BOOK & FLOW LAUNCH
        # -------------------------------------------------------------------------
        strong_lead_bull = lead_metric >= 0.55 and features.tfi_5s >= 0.10
        strong_lead_bear = lead_metric <= -0.55 and features.tfi_5s <= -0.10
        # Slight threshold easing when entering WITH a confirmed active trend pullback/reload
        trend_obi_bull = is_zero_spread_mode and uptrend_bias and eff_obi >= 0.38 and features.tfi_5s >= 0.28 and tfi2 >= 0.15 and features.delta_2s_bps >= 0.0
        trend_obi_bear = is_zero_spread_mode and downtrend_bias and eff_obi <= -0.38 and features.tfi_5s <= -0.28 and tfi2 <= -0.15 and features.delta_2s_bps <= 0.0
        obi_bull = (eff_obi >= 0.45 or trend_obi_bull or (eff_obi >= 0.28 and strong_lead_bull)) and not spoof_bull
        obi_bear = (eff_obi <= -0.45 or trend_obi_bear or (eff_obi <= -0.28 and strong_lead_bear)) and not spoof_bear
        flow_bull = (features.tfi_5s >= 0.35 and tfi2 >= 0.05) or trend_obi_bull or strong_lead_bull
        flow_bear = (features.tfi_5s <= -0.35 and tfi2 <= -0.05) or trend_obi_bear or strong_lead_bear

        if obi_bull and flow_bull:
            bull += 4
            if is_zero_spread_mode and uptrend_bias:
                regime = 'Trend Continuation'
                if uptrend_macro and uptrend_fast:
                    bull += 1
                    reasons.append('aligned with 5s + 1m uptrend')
            reasons.append(f'buyer depth (OBI {eff_obi:+.2f}) + aggressive buying ({int((features.tfi_5s + 1) * 50)}%)')
            if eff_obi >= 0.55:
                bull += 1
            if tfi2 >= 0.30:
                bull += 1
                is_fast_burst = True
            if multi_aligned and (features.composite_obi or 0.0) >= 0.25:
                bull += 1
                reasons.append(f'{features.fresh_venue_count} exchange books aligned')
        elif obi_bear and flow_bear:
            bear += 4
            if is_zero_spread_mode and downtrend_bias:
                regime = 'Trend Continuation'
                if downtrend_macro and downtrend_fast:
                    bear += 1
                    reasons.append('aligned with 5s + 1m downtrend')
            reasons.append(f'seller depth (OBI {eff_obi:+.2f}) + aggressive selling ({int((1 - features.tfi_5s) * 50)}%)')
            if eff_obi <= -0.55:
                bear += 1
            if tfi2 <= -0.30:
                bear += 1
                is_fast_burst = True
            if multi_aligned and (features.composite_obi or 0.0) <= -0.25:
                bear += 1
                reasons.append(f'{features.fresh_venue_count} exchange books aligned')
        else:
            if eff_obi >= 0.28 and not spoof_bull:
                bull += 2
            elif eff_obi <= -0.28 and not spoof_bear:
                bear += 2
            if features.tfi_5s >= 0.30 and tfi2 >= 0.0:
                bull += 1
            elif features.tfi_5s <= -0.30 and tfi2 <= 0.0:
                bear += 1

        # Cross-exchange + USDT-M Futures lead boost
        if lead_metric >= 0.80 and not spoof_bull:
            bull += 2
            is_fast_burst = True
            reasons.append(f'exchanges/futures lead DeTrade (+{lead_metric:.2f} bps)')
            if features.basis_dislocation_bps >= 0.45 or features.futures_lead_bps >= 0.55:
                bull += 1
        elif lead_metric >= 0.35 and bull >= 3 and not spoof_bull:
            bull += 1
        elif lead_metric <= -0.80 and not spoof_bear:
            bear += 2
            is_fast_burst = True
            reasons.append(f'exchanges/futures lead DeTrade ({lead_metric:.2f} bps)')
            if features.basis_dislocation_bps <= -0.45 or features.futures_lead_bps <= -0.55:
                bear += 1
        elif lead_metric <= -0.35 and bear >= 3 and not spoof_bear:
            bear += 1

        # Single-exchange spoof hard veto
        if spoof_bull and bull > bear:
            bull = 0
        elif spoof_bear and bear > bull:
            bear = 0

        # Counter-Trend hard veto in zero-spread mode: never launch DOWN into a strong uptrend (or vice versa)
        if is_zero_spread_mode:
            if bear > bull and strong_uptrend and lead_metric > -0.85:
                bear = 0
            elif bull > bear and strong_downtrend and lead_metric < 0.85:
                bull = 0

        # Falling-Knife hard veto (allows healthy turning pullback WITH an active trend!)
        if is_zero_spread_mode:
            knife_5 = max(0.15, 0.12 * vol_30)
            knife_15 = max(0.25, 0.20 * vol_30)
            healthy_up_pullback = (
                uptrend_bias
                and features.delta_2s_bps > 0.0
                and tfi2 >= 0.20
                and eff_obi >= 0.40
                and features.delta_15s_bps >= -0.40 * vol_30
                and features.delta_5s_bps >= -0.22 * vol_30
            )
            healthy_dn_pullback = (
                downtrend_bias
                and features.delta_2s_bps < 0.0
                and tfi2 <= -0.20
                and eff_obi <= -0.40
                and features.delta_15s_bps <= 0.40 * vol_30
                and features.delta_5s_bps <= 0.22 * vol_30
            )
            if bull > bear and lead_metric < 0.80 and not healthy_up_pullback:
                if features.delta_15s_bps < -knife_15 or features.delta_5s_bps < -knife_5:
                    bull = 0
            elif bear > bull and lead_metric > -0.80 and not healthy_dn_pullback:
                if features.delta_15s_bps > knife_15 or features.delta_5s_bps > knife_5:
                    bear = 0
        else:
            if bull > bear and lead_metric < 0.80:
                if features.delta_15s_bps < -0.25 or features.delta_5s_bps < -0.15:
                    bull = 0
            elif bear > bull and lead_metric > -0.80:
                if features.delta_15s_bps > 0.25 or features.delta_5s_bps > 0.15:
                    bear = 0

        # Volatility-adaptive Anti-Chase & Anti-Top/Anti-Bottom hard veto
        # Preserves exact 2.5 / 3.2 / 5.0 bps in calm markets while scaling cleanly in active sessions!
        lead_cushion = min(1.2, abs(lead_metric)) if ((bull > bear and lead_metric >= 0.80) or (bear > bull and lead_metric <= -0.80)) else 0.0
        if is_zero_spread_mode:
            max_chase_5 = max(2.5, 0.45 * vol_30) + (0.5 * lead_cushion)
            max_chase_15 = max(3.2, 0.85 * vol_30) + lead_cushion
            max_chase_30 = max(5.0, 1.35 * vol_30) + lead_cushion
            bull_range_block = (
                high_vol_regime
                and (
                    (uptrend_bias and features.range_pos_60s > 0.88)
                    or (not uptrend_bias and (features.range_pos_30s > 0.62 or features.range_pos_60s > 0.68))
                )
            )
            bear_range_block = (
                high_vol_regime
                and (
                    (downtrend_bias and features.range_pos_60s < 0.12)
                    or (not downtrend_bias and (features.range_pos_30s < 0.38 or features.range_pos_60s < 0.32))
                )
            )
        else:
            max_chase_5 = 2.5 + (0.5 * lead_cushion)
            max_chase_15 = max(3.2, 1.8 * ref_spread_bps) + lead_cushion
            max_chase_30 = max(5.0, 2.8 * ref_spread_bps) + lead_cushion
            bull_range_block = high_vol_regime and (features.range_pos_30s > 0.58 or features.range_pos_60s > 0.62)
            bear_range_block = high_vol_regime and (features.range_pos_30s < 0.42 or features.range_pos_60s < 0.38)

        if bull > bear:
            if (
                features.delta_5s_bps >= max_chase_5
                or features.delta_15s_bps >= max_chase_15
                or features.delta_30s_bps >= max_chase_30
                or bull_range_block
            ):
                bull = 0
        elif bear > bull:
            if (
                features.delta_5s_bps <= -max_chase_5
                or features.delta_15s_bps <= -max_chase_15
                or features.delta_30s_bps <= -max_chase_30
                or bear_range_block
            ):
                bear = 0

        # Wick-Rejection, Immediate Counter-Tick & B-Book Extreme Crowd-Skew Defense
        if features.range_10s_bps >= 1.20:
            if bull > bear and features.range_pos_10s < 0.30 and features.delta_2s_bps < -0.30:
                bull = max(0, bull - 2)
            elif bear > bull and features.range_pos_10s > 0.70 and features.delta_2s_bps > 0.30:
                bear = max(0, bear - 2)

        if features.delta_2s_bps <= -1.20 and bull > bear:
            bull = max(0, bull - 2)
        elif features.delta_2s_bps >= 1.20 and bear > bull:
            bear = max(0, bear - 2)

        if crowd_pct is not None:
            if bull > bear and crowd_pct >= 82.0:
                bull = max(0, bull - 2)
            elif bear > bull and crowd_pct <= 18.0:
                bear = max(0, bear - 2)

    margin = abs(bull - bear)
    tentative_dir = SignalDirection.UP if bull > bear else (SignalDirection.DOWN if bear > bull else SignalDirection.NO_TRADE)
    top_score = max(bull, bear)
    dir_key = (
        tentative_dir.value
        if tentative_dir != SignalDirection.NO_TRADE
        else ('UP' if preferred_opt.high_odds_pct >= preferred_opt.low_odds_pct else 'DOWN')
    )

    # -------------------------------------------------------------------------
    # STEP 5: PAYOUT-AWARE EV TIMER SELECTION (Zero-Spread High Low vs Legacy Spread)
    # -------------------------------------------------------------------------
    def _move_for_seconds(sec: int) -> float:
        if sec <= 15:
            return features.realized_15s_move
        if sec <= 30:
            return features.realized_30s_move
        if sec <= 60:
            return features.realized_60s_move
        return features.realized_60s_move * math.sqrt(sec / 60.0)

    best_opt: SpreadContractOption | None = None
    best_rank = -999.0
    best_ratio = 0.0
    best_ev = -1.0
    best_p_win = 0.50
    best_vol_ok = False

    if is_zero_spread_mode:
        # Calibrated directional alpha z-score discounted for realistic +2s to +3s human click latency
        # (grounded in non-overlapping 8h Binance microstructure audit: 75% at +0s -> ~65% at +3s).
        if regime in {'Exhaustion Reversal', 'Support Bounce'}:
            base_z = 0.20 + 0.055 * min(4, max(0, top_score - 4))
        elif regime in {'Macro 3m Reversal', 'Macro 3m Bounce'}:
            base_z = 0.18 + 0.050 * min(4, max(0, top_score - 4))
        elif is_reversal:
            base_z = 0.16 + 0.050 * min(4, max(0, top_score - 4))
        else:
            # Order-book launches decay faster on human click lag -> require extra conviction
            base_z = 0.16 + 0.055 * min(4, max(0, top_score - 4))
        if top_score < min_score or margin < min_margin:
            base_z = 0.02 * top_score

        has_better_payout_alt = any(
            o.odds_for_direction(dir_key) >= 80.0 for o in avail_options
        )
        dir_macro_opt = next(
            (o for o in avail_options if o.delay_seconds >= 120 and o.odds_for_direction(dir_key) >= 80.0),
            None,
        )
        any_dir_payout_ok = False
        for opt in avail_options:
            payout_pct = opt.odds_for_direction(dir_key)
            if payout_pct < eff_min_payout:
                continue
            any_dir_payout_ok = True
            # Per Option A: skip weak BTC 1m (+75%) unless edge is extreme (score>=7, margin>=4)
            is_weak_1m = opt.delay_seconds == 60 and payout_pct < 80.0
            if is_weak_1m and has_better_payout_alt and not (top_score >= 7 and margin >= 4):
                continue

            payout_mult = payout_pct / 100.0
            typ_move_bps = (_move_for_seconds(opt.delay_seconds) / features.entry_price * 10000.0) if features.entry_price > 0 else 0.0
            live_rng = (
                max(features.range_15s_bps, features.range_10s_bps)
                if opt.delay_seconds <= 15
                else max(features.range_30s_bps, features.range_60s_bps * 0.65, features.range_15s_bps)
            )
            # Dead-flat tie guard: block freshly frozen markets directly using live_rng when live samples exist
            min_flat_bps = 0.85 if opt.delay_seconds <= 30 else 0.40
            if features.has_live_range_sample:
                has_motion = live_rng >= min_flat_bps
            else:
                has_motion = (
                    (live_rng <= 0.0 and typ_move_bps <= 0.0)
                    or (live_rng >= min_flat_bps if live_rng > 0.0 else typ_move_bps >= min_flat_bps)
                )
            ratio = typ_move_bps

            # Horizon selection preference calibrated for calm human entries, trend behavior & exact payouts:
            if opt.delay_seconds <= 15:
                # SOL 15s (+85%): strong momentum continuation (57% live), poor mean-reversion (42.7% live)
                # -> block weak 15s reversal knife-catches completely; favor crisp fast trend/book bursts!
                if is_reversal:
                    horizon_mult = 0.50
                elif is_fast_burst:
                    horizon_mult = 1.08
                else:
                    horizon_mult = 0.88
            elif opt.delay_seconds <= 30:
                # BTC 30s (+85%) / SOL 30s (+80%): core sweet spot for launches, trend continuations & reversals
                if is_macro_reversal and dir_macro_opt is not None:
                    horizon_mult = 0.94
                else:
                    horizon_mult = 1.08
            elif opt.delay_seconds <= 60:
                # BTC 1m (+75%): only fires when extreme edge bypasses the gate above
                horizon_mult = 0.92
            else:
                # BTC 2m (+80%): zero ties & calm 10s window — require fresh elite order-book consensus
                # (never late exhausted chases after big 3m moves, and never weak 15s/30s micro-fades!)
                dir_sign = 1.0 if tentative_dir == SignalDirection.UP else -1.0
                opp_macro = (
                    (tentative_dir == SignalDirection.UP and downtrend_macro)
                    or (tentative_dir == SignalDirection.DOWN and uptrend_macro)
                )
                not_chasing_3m = (features.delta_180s_bps * dir_sign) <= max(14.0, 2.0 * vol_30)
                books_ok_2m = (not has_composite) or (features.fresh_venue_count >= 4 and features.venue_agreement >= 0.67)
                elite_2m_launch = (
                    not is_reversal
                    and not opp_macro
                    and not_chasing_3m
                    and books_ok_2m
                    and (eff_obi * dir_sign) >= 0.48
                    and (features.tfi_5s * dir_sign) >= 0.35
                    and (tfi2 * dir_sign) >= 0.20
                )
                if is_macro_reversal:
                    horizon_mult = 1.24
                elif is_reversal and abs(eff_obi) >= 0.42 and abs(tfi2) >= 0.25 and abs(features.delta_180s_bps) >= max(10.0, 1.5 * vol_30):
                    horizon_mult = 1.12
                elif elite_2m_launch:
                    horizon_mult = 1.06
                else:
                    horizon_mult = 0.55

            z_net = base_z * horizon_mult
            p_win = max(0.05, min(0.70, _norm_cdf(z_net)))
            # Conservative tie friction drag (shorter expiries have higher exact-tie risk)
            tie_drag = 0.012 if opt.delay_seconds <= 30 else 0.003
            ev = (p_win * payout_mult) - (1.0 - p_win) - tie_drag

            rank = (100.0 + ev) if has_motion else (live_rng - 10.0)
            if is_weak_1m:
                rank -= 0.05  # Prefer 30s (+85%) / 2m (+80%) whenever close
            if rank > best_rank:
                best_rank = rank
                best_opt = opt
                best_ratio = ratio
                best_p_win = p_win
                best_ev = ev
                best_vol_ok = has_motion

        if best_opt is None:
            if not any_dir_payout_ok and tentative_dir != SignalDirection.NO_TRADE:
                top_dir_pay = max(o.odds_for_direction(dir_key) for o in avail_options)
                return SpreadDecision(
                    direction=SignalDirection.NO_TRADE,
                    quality='PAYOUT_TOO_LOW',
                    bull_score=bull,
                    bear_score=bear,
                    margin=margin,
                    confidence_pct=50,
                    regime_label='Payout Protection',
                    reason=(
                        f'{features.game_market} {dir_key} payout dropped to +{top_dir_pay:.0f}% '
                        f'(below our +{eff_min_payout:.0f}% minimum edge threshold).'
                    ),
                    selected_option=preferred_opt,
                    entry_price=features.entry_price,
                    target_price=None,
                    move_to_spread_ratio=0.0,
                    stake_tier='DEFENSIVE',
                    stake_recommendation='🛡️ Payout Too Low',
                )
            best_opt = preferred_opt
    else:
        # Legacy explicit spread > 0 EV path (preserved for spread-barrier unit tests)
        base_alpha_z = 0.14 * max(0, top_score - 2) + 0.06 * max(0, margin - 1)
        for opt in avail_options:
            typ_move = _move_for_seconds(opt.delay_seconds)
            ratio = typ_move / opt.spread if opt.spread > 0 else 0.0
            payout_mult = opt.odds_for_direction(dir_key) / 100.0
            opt_spread_bps = (opt.spread / features.entry_price * 10000.0) if features.entry_price > 0 else 1.0
            tight_spread = (opt_spread_bps <= 0.65) or (high_vol_regime and ratio >= 4.0)
            tight_alt_15 = (
                opt.delay_seconds <= 15
                and not is_reversal
                and payout_mult >= 1.05
                and ((opt_spread_bps <= 0.55 and ratio >= 1.6) or (high_vol_regime and ratio >= 4.0))
            )
            wide_launch = (not is_reversal and opt_spread_bps >= 1.45 and not (high_vol_regime and ratio >= 4.0))
            if opt.delay_seconds <= 15:
                live_rng = max(features.range_15s_bps, features.range_10s_bps * 1.2)
                min_rng_mult = 2.1 if tight_alt_15 else (3.6 if wide_launch else 3.0)
            elif opt.delay_seconds <= 30:
                live_rng = max(features.range_30s_bps, features.range_15s_bps * 1.35)
                min_rng_mult = 3.5 if wide_launch else (2.1 if tight_spread else (2.5 if is_reversal else 2.6))
            else:
                live_rng = max(features.range_30s_bps * 1.35, features.range_15s_bps * 1.6)
                min_rng_mult = 3.5 if wide_launch else (2.2 if tight_spread else 2.8)
            eff_min_ratio = max(min_move_to_spread, 2.2) if wide_launch else min_move_to_spread
            range_ok = True if live_rng <= 0 else (live_rng >= min_rng_mult * opt_spread_bps)
            vol_ok = (ratio >= eff_min_ratio) and range_ok
            if opt.delay_seconds <= 15:
                horizon_mult = 1.20 if tight_alt_15 else (0.96 if (is_fast_burst and not is_reversal and payout_mult >= 1.10) else 0.84)
            elif opt.delay_seconds <= 30:
                horizon_mult = 1.16
            else:
                horizon_mult = 0.72
            barrier_z_penalty = 1.0 / max(ratio, 0.20)
            z_net = (base_alpha_z * horizon_mult) - (0.62 * barrier_z_penalty)
            p_win = max(0.05, min(0.82, _norm_cdf(z_net)))
            ev = (p_win * payout_mult) - (1.0 - p_win)
            rank = (100.0 + ev) if vol_ok else (ratio - 10.0)
            if rank > best_rank:
                best_rank = rank
                best_opt = opt
                best_ratio = ratio
                best_p_win = p_win
                best_ev = ev
                best_vol_ok = vol_ok

    assert best_opt is not None

    # Gate 1: Dead-Flat Tie Guard (zero-spread) or Spread Volatility Gate (legacy spread)
    if not best_vol_ok:
        if is_zero_spread_mode:
            return SpreadDecision(
                direction=SignalDirection.NO_TRADE,
                quality='DEAD_FLAT',
                bull_score=bull,
                bear_score=bear,
                margin=margin,
                confidence_pct=50,
                regime_label='Flat Price Protection',
                reason=f'{features.game_market} price is frozen right now — skipping to avoid exact-tie settlement risk.',
                selected_option=best_opt,
                entry_price=features.entry_price,
                target_price=None,
                move_to_spread_ratio=best_ratio,
                stake_tier='DEFENSIVE',
                stake_recommendation='🛡️ Wait ~10s & Scan Again',
                expected_value=best_ev,
                win_prob_est=best_p_win,
            )
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='SPREAD_TOO_WIDE',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Spread Protection',
            reason=(
                f'Live {best_opt.delay_seconds}s volatility ({best_ratio:.2f}x spread) is too quiet '
                f'to safely clear the {best_opt.spread:g} spread barrier.'
            ),
            selected_option=best_opt,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=best_ratio,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Wait ~10s & Scan Again',
            expected_value=best_ev,
            win_prob_est=best_p_win,
        )

    # Gate 2: Directional Conviction Gate (+ Stage-1 ARMED pre-alert metadata!)
    if tentative_dir == SignalDirection.NO_TRADE or top_score < min_score or margin < min_margin:
        armed_dir, armed_rsn, armed_sec, armed_pay = _detect_armed_setup(
            features,
            eff_obi,
            stretch_15,
            stretch_30,
            spoof_bull,
            spoof_bear,
            preferred_opt,
            macro_opt,
            vol_30=vol_30,
            strong_uptrend=strong_uptrend,
            strong_downtrend=strong_downtrend,
        )
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='HOLD / CHOP DETECTED',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Balanced Order Flow',
            reason='No high-edge Exhaustion Reversal or Multi-Exchange Launch detected yet; skipping choppy flow.',
            selected_option=best_opt,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=best_ratio,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Skip & Scan Again',
            expected_value=best_ev,
            win_prob_est=best_p_win,
            armed_direction=armed_dir,
            armed_reason=armed_rsn,
            armed_delay_seconds=armed_sec,
            armed_payout_pct=armed_pay,
        )

    # Gate 3: Positive Mathematical EV Gate after Exact Payout
    min_req_ev = 0.08 if (is_zero_spread_mode and best_opt.delay_seconds == 60 and best_opt.odds_for_direction(dir_key) < 80.0) else 0.03
    if best_ev < min_req_ev:
        armed_dir, armed_rsn, armed_sec, armed_pay = _detect_armed_setup(
            features,
            eff_obi,
            stretch_15,
            stretch_30,
            spoof_bull,
            spoof_bear,
            preferred_opt,
            macro_opt,
            vol_30=vol_30,
            strong_uptrend=strong_uptrend,
            strong_downtrend=strong_downtrend,
        )
        dur_lbl = format_duration_label(best_opt.delay_seconds)
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='LOW_EDGE' if is_zero_spread_mode else 'SPREAD_TOO_WIDE',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Edge Protection' if is_zero_spread_mode else 'Spread Protection',
            reason=(
                f'Directional edge ({best_p_win*100:.1f}% est. win prob) is too thin for '
                f'{dur_lbl} at +{best_opt.odds_for_direction(dir_key):.0f}% payout '
                f'(needs > {best_opt.break_even_win_rate(dir_key)*100.0:.1f}% breakeven).'
            ),
            selected_option=best_opt,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=best_ratio,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Wait ~10s & Scan Again',
            expected_value=best_ev,
            win_prob_est=best_p_win,
            armed_direction=armed_dir,
            armed_reason=armed_rsn,
            armed_delay_seconds=armed_sec,
            armed_payout_pct=armed_pay,
        )

    target_price = (
        features.entry_price
        if is_zero_spread_mode
        else (
            features.entry_price + best_opt.spread
            if tentative_dir == SignalDirection.UP
            else features.entry_price - best_opt.spread
        )
    )

    # Internal calibrated confidence field (kept honest; Telegram card shows Setup + Est. EV, never fake 96%)
    confidence_pct = max(55, min(78, int(round(best_p_win * 100.0))))
    # Reserve STRONG exclusively for elite multi-exchange consensus (not 86% of baseline signals)
    if is_zero_spread_mode:
        venue_elite = (not has_composite) or (features.fresh_venue_count >= 4 and features.venue_agreement >= 0.67)
        quality = (
            'STRONG'
            if (top_score >= 7 and margin >= 4 and best_ev >= 0.14 and venue_elite)
            else 'CONFIRMED'
        )
    else:
        quality = 'STRONG' if (top_score >= 6 and margin >= 3 and best_ev >= 0.08) else 'CONFIRMED'
    tier = 'PRIME' if quality == 'STRONG' else 'STANDARD'
    rec = '🔥 High Conviction' if quality == 'STRONG' else '⚡ Standard Stake'

    # Calm human-latency entry window calibrated to zero-spread decay curve:
    # - 15s (SOL fast burst) -> 4s (or 2s legacy spread)
    # - 30s Launch -> 6s (4s legacy spread)
    # - 30s Exhaustion / Macro Reversal -> 8s (5s legacy spread)
    # - 60s / 120s (2m BTC) -> 10s calm window
    if is_zero_spread_mode:
        if best_opt.delay_seconds <= 15:
            entry_window_s = 4
        elif best_opt.delay_seconds <= 30:
            entry_window_s = 8 if is_reversal else 6
        else:
            entry_window_s = 10
    else:
        entry_window_s = 2 if best_opt.delay_seconds <= 15 else (5 if is_reversal else 4)

    dur_lbl = format_duration_label(best_opt.delay_seconds)
    summary_reason = (
        '; '.join(reasons[:3])
        if reasons
        else f'{tentative_dir.value} edge on {dur_lbl} (+{best_opt.odds_for_direction(dir_key):.0f}%)'
    )

    return SpreadDecision(
        direction=tentative_dir,
        quality=quality,
        bull_score=bull,
        bear_score=bear,
        margin=margin,
        confidence_pct=confidence_pct,
        regime_label=regime,
        reason=summary_reason,
        selected_option=best_opt,
        entry_price=features.entry_price,
        target_price=target_price,
        move_to_spread_ratio=best_ratio,
        stake_tier=tier,
        stake_recommendation=rec,
        expected_value=best_ev,
        win_prob_est=best_p_win,
        entry_window_seconds=entry_window_s,
    )
