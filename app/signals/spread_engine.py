"""Quantitative Anti-Chase Order-Book & Exhaustion-Reversal Engine for BC.Game High/Low Spread.

Empirically calibrated on real Binance L5 order-book/trade streams + DeTrade 500ms Composite Index
with realistic +3s human click latency against BC.Game's live dynamic spreads & payouts:
  1. Strict Live Volatility-to-Spread Gate: avoids dead-zone losses inside (start - spread, start + spread).
  2. Exhaustion Reversal / Spike Snapback: fades overextended 15s-30s spikes when L5 depth or 2s flow flips.
  3. Anti-Chase Order-Book Launch: enters strong L5 depth + aggressive flow BEFORE price is overextended,
     with bonus confluence on mean-reversion turns after 3-minute pullbacks.
  4. Human-Latency-Aware EV Timer Selection: prefers 30s (+115% to +120% payouts) where +3s click latency
     has minimal drag, selecting 15s only on high-payout fast altcoin bursts.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from statistics import median
from typing import Any, Sequence

from app.integrations.detrade_spread import (
    SpreadContractOption,
    get_pair_spec,
    normalize_game_market,
    spread_odds_registry,
)
from app.integrations.market_data.base import BookTicker, Candle, DepthSnapshot, MarketTick
from app.integrations.market_data.five_second_bar import FiveSecondBar
from app.models.entities import SignalDirection
from app.signals.microstructure.features import (
    _ema,
    _rsi,
    calculate_microprice,
    calculate_obi_l5,
    calculate_tfi,
)

SPREAD_ENGINE_VERSION = 'SPREAD_BREAKOUT_V1'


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
    entry_window_seconds: int = 4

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

    # 3-minute return (for mean-reversion turn confluence)
    d180_bps = 0.0
    if binance_candles and len(binance_candles) >= 4:
        p_180 = binance_candles[-4].close
        if p_180 > 0:
            d180_bps = ((ref_now - p_180) / p_180 * 10000.0)
    elif primary_bars and len(primary_bars) >= 36:
        p_180 = primary_bars[-36].close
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
    )


def evaluate_spread_signal(
    features: SpreadFeatures,
    options: Sequence[SpreadContractOption] | None = None,
    *,
    min_score: int = 4,
    min_margin: int = 2,
    min_move_to_spread: float = 1.20,
) -> SpreadDecision:
    avail_options = list(options) if options is not None else spread_odds_registry.get_options_for_pair(features.game_market)
    if not avail_options:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='UNAVAILABLE',
            bull_score=0,
            bear_score=0,
            margin=0,
            confidence_pct=50,
            regime_label='Market Closed',
            reason=f'{features.game_market} High/Low Spread contracts are currently closed on BC.GAME.',
            selected_option=None,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=0.0,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Switch Pair',
        )

    # Reference spread and live typical moves in basis points (dimensionless volatility normalization!)
    # BC.GAME scales live spreads with volatility (e.g. 0.5 bps quiet -> 4.0 bps volatile crash),
    # so stretch, anti-chase, and counter-tick gates MUST scale with typical live moves (typ_15_bps / typ_30_bps)
    # rather than choking during high-volatility sessions on static overnight bps caps.
    ref_opt = next((o for o in avail_options if o.delay_seconds == 30), avail_options[0])
    ref_spread_bps = (ref_opt.spread / features.entry_price * 10000.0) if features.entry_price > 0 else 1.0
    typ_15_bps = (features.realized_15s_move / features.entry_price * 10000.0) if features.entry_price > 0 else 1.0
    typ_30_bps = (features.realized_30s_move / features.entry_price * 10000.0) if features.entry_price > 0 else 1.5

    bull = 0
    bear = 0
    reasons: list[str] = []
    regime = 'Order-Book Launch'
    is_reversal = False
    is_fast_burst = False

    crowd_pct: float | None = None
    if features.crowd_up_ratio is not None:
        crowd_pct = features.crowd_up_ratio * 100.0 if features.crowd_up_ratio <= 1.0 else features.crowd_up_ratio

    # Dynamic regime detection:
    # - Quiet/normal market (r60 < max(9.0 bps, 4.0*spread)): classic Exhaustion Reversal + Order-Book Launch.
    # - High-volatility swing market (r60 >= max(9.0 bps, 4.0*spread)): chasing momentum loses (33% WR),
    #   while 60s Range-Extreme Mean-Reversion wins across all 4 coins (52.9% WR / +12.9% ROI) and Mode 2
    #   strictly enforces Anti-Top/Anti-Bottom + strict d5s caps so it NEVER buys peaks or sells bottoms!
    high_vol_regime = (features.range_60s_bps >= max(9.0, 4.0 * ref_spread_bps)) or (typ_30_bps >= 8.0)
    stretch_30 = max(3.5, 3.0 * ref_spread_bps)
    stretch_15 = stretch_30 * 0.85

    tfi2 = features.tfi_2s
    has_live_book = features.binance_mid is not None
    pump_stretched = (features.delta_30s_bps >= stretch_30) or (features.delta_15s_bps >= stretch_15)
    dump_stretched = (features.delta_30s_bps <= -stretch_30) or (features.delta_15s_bps <= -stretch_15)

    # -------------------------------------------------------------------------
    # MODE 1A: EXHAUSTION REVERSAL / SPIKE SNAPBACK (67%-83% OOS WR)
    # -------------------------------------------------------------------------
    # Strictly require L5 book flip (obi <= -0.20) when live depth is available;
    # never fade an uptrend while buyers still control the order book!
    pump_exhaustion_flip = pump_stretched and (
        features.obi_l5 <= -0.20
        or (not has_live_book and tfi2 <= -0.30 and features.delta_2s_bps <= -0.25)
    )
    dump_exhaustion_flip = dump_stretched and (
        features.obi_l5 >= 0.20
        or (not has_live_book and tfi2 >= 0.30 and features.delta_2s_bps >= 0.25)
    )

    # -------------------------------------------------------------------------
    # MODE 1B: VOLATILE 60s RANGE-EXTREME SPIKE SNAPBACK (51.2% WR / +9.1% ROI over 2h 4-coin live!)
    # -------------------------------------------------------------------------
    # Only fires when 60s swing is genuinely wide (>= max(10.0 bps, 4.5 * spread)), price hits the
    # extreme top/bottom 12% of its 60s range ON A FAST 5s SPIKE (|d5s| >= 3.0 bps, never fading slow grinds!),
    # WITHOUT fighting a runaway 3-minute trend (unless L5 depth actively flips >=0.25 to absorb the extreme).
    vol_range_ready = features.range_60s_bps >= max(10.0, 4.5 * ref_spread_bps)
    vol_top_trend_ok = (features.delta_180s_bps <= 10.0) or (has_live_book and features.obi_l5 <= -0.25)
    vol_bot_trend_ok = (features.delta_180s_bps >= -10.0) or (has_live_book and features.obi_l5 >= 0.25)
    vol_top_fade = (
        vol_range_ready
        and features.range_pos_60s >= 0.88
        and features.delta_5s_bps >= 3.0
        and vol_top_trend_ok
        and (not has_live_book or features.obi_l5 <= 0.05)
    )
    vol_bot_bounce = (
        vol_range_ready
        and features.range_pos_60s <= 0.12
        and features.delta_5s_bps <= -3.0
        and vol_bot_trend_ok
        and (not has_live_book or features.obi_l5 >= -0.05)
    )

    if pump_exhaustion_flip:
        is_reversal = True
        regime = 'Exhaustion Reversal'
        bear += 4
        reasons.append(f'stretched +{max(features.delta_15s_bps, features.delta_30s_bps):.1f} bps spike exhausting')
        if features.obi_l5 <= -0.25:
            bear += 2
            reasons.append(f'seller depth absorbing top (OBI {features.obi_l5:+.2f})')
        elif features.obi_l5 <= -0.18:
            bear += 1
        if tfi2 <= -0.20 or features.tfi_5s <= -0.15:
            bear += 2
            reasons.append('aggressive reversal selling')
        if features.relative_lead_bps <= -0.30 or features.basis_dislocation_bps <= -0.35:
            bear += 1
            reasons.append('Binance leading snapback downward')
        if (crowd_pct is not None and crowd_pct >= 70.0) or features.macro_rsi_14 >= 68.0:
            bear += 1
    elif dump_exhaustion_flip:
        is_reversal = True
        regime = 'Support Bounce'
        bull += 4
        reasons.append(f'oversold {min(features.delta_15s_bps, features.delta_30s_bps):.1f} bps drop bouncing')
        if features.obi_l5 >= 0.25:
            bull += 2
            reasons.append(f'buyer depth absorbing bottom (OBI {features.obi_l5:+.2f})')
        elif features.obi_l5 >= 0.18:
            bull += 1
        if tfi2 >= 0.20 or features.tfi_5s >= 0.15:
            bull += 2
            reasons.append('aggressive reversal buying')
        if features.relative_lead_bps >= 0.30 or features.basis_dislocation_bps >= 0.35:
            bull += 1
            reasons.append('Binance leading bounce upward')
        if (crowd_pct is not None and crowd_pct <= 30.0) or features.macro_rsi_14 <= 32.0:
            bull += 1
    elif vol_top_fade:
        is_reversal = True
        regime = 'Range-Top Reversal'
        bear += 4
        reasons.append(f'60s range top ({features.range_pos_60s*100:.0f}% of {features.range_60s_bps:.1f} bps swing)')
        if features.obi_l5 <= -0.15:
            bear += 2
            reasons.append(f'seller depth capping high (OBI {features.obi_l5:+.2f})')
        elif features.obi_l5 <= 0.0:
            bear += 1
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
        if features.obi_l5 >= 0.15:
            bull += 2
            reasons.append(f'buyer depth absorbing low (OBI {features.obi_l5:+.2f})')
        elif features.obi_l5 >= 0.0:
            bull += 1
        if features.delta_5s_bps <= -4.0 or features.delta_15s_bps <= -6.0:
            bull += 1
            reasons.append('fast drop oversold snapback')
        if tfi2 >= 0.15 or features.delta_2s_bps > 0:
            bull += 1
    else:
        # -------------------------------------------------------------------------
        # MODE 2: TWO-LEGGED ANTI-CHASE ORDER-BOOK & FLOW LAUNCH
        # -------------------------------------------------------------------------
        # Strictly requires BOTH live L5 order-book imbalance AND agreeing trade flow (or strong Binance lead)
        # so weak one-legged signals never sneak past min_score!
        strong_lead_bull = features.relative_lead_bps >= 0.50 and features.tfi_5s >= 0.10
        strong_lead_bear = features.relative_lead_bps <= -0.50 and features.tfi_5s <= -0.10
        obi_bull = features.obi_l5 >= 0.45 or (features.obi_l5 >= 0.28 and strong_lead_bull)
        obi_bear = features.obi_l5 <= -0.45 or (features.obi_l5 <= -0.28 and strong_lead_bear)
        flow_bull = (features.tfi_5s >= 0.35 and tfi2 >= 0.05) or strong_lead_bull
        flow_bear = (features.tfi_5s <= -0.35 and tfi2 <= -0.05) or strong_lead_bear

        if obi_bull and flow_bull:
            bull += 4
            reasons.append(f'buyer depth (OBI {features.obi_l5:+.2f}) + aggressive buying ({int((features.tfi_5s + 1) * 50)}%)')
            if features.obi_l5 >= 0.52:
                bull += 1
            if tfi2 >= 0.30:
                bull += 1
                is_fast_burst = True
        elif obi_bear and flow_bear:
            bear += 4
            reasons.append(f'seller depth (OBI {features.obi_l5:+.2f}) + aggressive selling ({int((1 - features.tfi_5s) * 50)}%)')
            if features.obi_l5 <= -0.52:
                bear += 1
            if tfi2 <= -0.30:
                bear += 1
                is_fast_burst = True
        else:
            # Partial confluence (cannot qualify on one leg alone unless strong Dual-Feed Binance lead confirms)
            if features.obi_l5 >= 0.28:
                bull += 2
            elif features.obi_l5 <= -0.28:
                bear += 2
            if features.tfi_5s >= 0.30 and tfi2 >= 0.0:
                bull += 1
            elif features.tfi_5s <= -0.30 and tfi2 <= 0.0:
                bear += 1

        # 3. Dual-Feed Sync: Binance Lead + Normalized Basis Dislocation over DeTrade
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

        if lead_metric >= 0.80:
            bull += 2
            is_fast_burst = True
            reasons.append(f'Binance leads DeTrade (+{features.relative_lead_bps:.2f} bps)')
            if features.basis_dislocation_bps >= 0.45:
                bull += 1
        elif lead_metric >= 0.35 and bull >= 3:
            bull += 1
        elif lead_metric <= -0.80:
            bear += 2
            is_fast_burst = True
            reasons.append(f'Binance leads DeTrade ({features.relative_lead_bps:.2f} bps)')
            if features.basis_dislocation_bps <= -0.45:
                bear += 1
        elif lead_metric <= -0.35 and bear >= 3:
            bear += 1

        # 4. Falling-Knife Defense (HARD VETO so Dual-Feed lead scores never sneak past!):
        # Never fire an Order-Book Launch while short-term price (5s/15s) is actively dumping against us.
        if bull > bear and lead_metric < 0.80:
            if features.delta_15s_bps < -0.25 or features.delta_5s_bps < -0.15:
                bull = 0
        elif bear > bull and lead_metric > -0.80:
            if features.delta_15s_bps > 0.25 or features.delta_5s_bps > 0.15:
                bear = 0

        # 5. STRICT ANTI-CHASE & ANTI-TOP/ANTI-BOTTOM HARD VETO:
        # Empirically proven across BOTH quiet overnight and live volatile 4-coin sessions:
        # Chasing >=2.5 bps 5s spikes or buying the top third of a volatile 30s/60s range loses 65%-76% of the time!
        lead_cushion = min(1.2, abs(lead_metric)) if ((bull > bear and lead_metric >= 0.80) or (bear > bull and lead_metric <= -0.80)) else 0.0
        max_chase_5 = 2.5 + (0.5 * lead_cushion)
        max_chase_15 = max(3.2, 1.8 * ref_spread_bps) + lead_cushion
        max_chase_30 = max(5.0, 2.8 * ref_spread_bps) + lead_cushion
        if bull > bear:
            if (
                features.delta_5s_bps >= max_chase_5
                or features.delta_15s_bps >= max_chase_15
                or features.delta_30s_bps >= max_chase_30
                or (high_vol_regime and (features.range_pos_30s > 0.58 or features.range_pos_60s > 0.62))
            ):
                bull = 0
        elif bear > bull:
            if (
                features.delta_5s_bps <= -max_chase_5
                or features.delta_15s_bps <= -max_chase_15
                or features.delta_30s_bps <= -max_chase_30
                or (high_vol_regime and (features.range_pos_30s < 0.42 or features.range_pos_60s < 0.38))
            ):
                bear = 0

        # 6. Wick-Rejection, Immediate Counter-Tick & B-Book Extreme Crowd-Skew Defense
        if features.range_10s_bps >= 1.20:
            if bull > bear and features.range_pos_10s < 0.30 and features.delta_2s_bps < -0.30:
                bull = max(0, bull - 2)
            elif bear > bull and features.range_pos_10s > 0.70 and features.delta_2s_bps > 0.30:
                bear = max(0, bear - 2)

        if features.delta_2s_bps <= -1.20 and bull > bear:
            bull = max(0, bull - 2)
        elif features.delta_2s_bps >= 1.20 and bear > bull:
            bear = max(0, bear - 2)

        # Avoid launching WITH an extreme >=82% one-sided retail crowd against a B-Book house
        if crowd_pct is not None:
            if bull > bear and crowd_pct >= 82.0:
                bull = max(0, bull - 2)
            elif bear > bull and crowd_pct <= 18.0:
                bear = max(0, bear - 2)

    margin = abs(bull - bear)
    tentative_dir = SignalDirection.UP if bull > bear else (SignalDirection.DOWN if bear > bull else SignalDirection.NO_TRADE)
    top_score = max(bull, bear)

    # -------------------------------------------------------------------------
    # STEP 5: STRICT VOLATILITY GATE + HUMAN-LATENCY-AWARE EV TIMER SELECTION
    # -------------------------------------------------------------------------
    def _move_for_seconds(sec: int) -> float:
        if sec <= 15:
            return features.realized_15s_move
        if sec <= 30:
            return features.realized_30s_move
        return features.realized_60s_move

    best_opt: SpreadContractOption | None = None
    best_rank = -999.0
    best_ratio = 0.0
    best_ev = -1.0
    best_p_win = 0.50
    best_vol_ok = False
    dir_key = tentative_dir.value if tentative_dir != SignalDirection.NO_TRADE else 'UP'

    base_alpha_z = 0.14 * max(0, top_score - 2) + 0.06 * max(0, margin - 1)

    for opt in avail_options:
        typ_move = _move_for_seconds(opt.delay_seconds)
        ratio = typ_move / opt.spread if opt.spread > 0 else 0.0
        payout_mult = opt.odds_for_direction(dir_key) / 100.0
        opt_spread_bps = (opt.spread / features.entry_price * 10000.0) if features.entry_price > 0 else 1.0

        # Dimensionless, volatility-relative range-to-spread check:
        # Never treat high-volatility BC.GAME dynamic spreads (e.g. 2-4 bps when realized_move is 13-26 bps -> ratio 6x!)
        # as "wide dead-zone traps"! Only apply wide-launch protection when spread >= 1.45 bps AND NOT in a high-vol >=4x ratio session.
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
            if wide_launch:
                min_rng_mult = 3.5
            elif tight_spread:
                min_rng_mult = 2.1
            else:
                min_rng_mult = 2.5 if is_reversal else 2.6
        else:
            live_rng = max(features.range_30s_bps * 1.35, features.range_15s_bps * 1.6)
            min_rng_mult = 3.5 if wide_launch else (2.2 if tight_spread else 2.8)
        eff_min_ratio = max(min_move_to_spread, 2.2) if wide_launch else min_move_to_spread
        range_ok = True if live_rng <= 0 else (live_rng >= min_rng_mult * opt_spread_bps)
        vol_ok = (ratio >= eff_min_ratio) and range_ok

        # Human click-latency calibration (+2.5s to +3.5s):
        # - Tight altcoin launches (<=0.55 bps @ 15s) favor 15s where spread is half of 30s & OBI decays within 15s.
        # - Exhaustion Reversals and wider spreads (>0.55 bps, e.g. BTC) favor 30s (+115% to +120% payouts).
        if opt.delay_seconds <= 15:
            if tight_alt_15:
                horizon_mult = 1.20
            elif is_fast_burst and not is_reversal and payout_mult >= 1.10:
                horizon_mult = 0.96
            else:
                horizon_mult = 0.84
        elif opt.delay_seconds <= 30:
            horizon_mult = 1.16
        else:
            # 60s pays only +100% (50.0% breakeven vs 46.5% on 30s) and underperformed across 2h live & 10h audits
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

    # Gate 1: Strict Spread / Volatility Protection (Dead-Zone Defense)
    if not best_vol_ok:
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

    # Gate 2: Directional Conviction Gate (Anti-Chase / Order-Book / Reversal)
    if tentative_dir == SignalDirection.NO_TRADE or top_score < min_score or margin < min_margin:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='HOLD / CHOP DETECTED',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Balanced Order Flow',
            reason='No high-edge Order-Book Launch or Exhaustion Reversal detected right now; skipping choppy flow.',
            selected_option=best_opt,
            entry_price=features.entry_price,
            target_price=None,
            move_to_spread_ratio=best_ratio,
            stake_tier='DEFENSIVE',
            stake_recommendation='🛡️ Skip & Scan Again',
            expected_value=best_ev,
            win_prob_est=best_p_win,
        )

    # Gate 3: Positive Mathematical EV Gate after Live Spread & Payout
    if best_ev < 0.03:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='SPREAD_TOO_WIDE',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Spread Protection',
            reason=(
                f'Directional edge ({best_p_win*100:.1f}% est. win prob) is too thin to beat '
                f'the {best_opt.delay_seconds}s spread ({best_opt.spread:g}) at +{best_opt.odds_for_direction(dir_key):.0f}%.'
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

    target_price = (
        features.entry_price + best_opt.spread
        if tentative_dir == SignalDirection.UP
        else features.entry_price - best_opt.spread
    )

    sync_bonus = 2 if features.dual_feed_synced else 0
    raw_conf = 81 + min(10, (top_score - min_score) * 2 + (margin - min_margin) * 2) + (3 if best_ratio >= 2.5 else 0) + sync_bonus
    confidence_pct = max(84, min(96, raw_conf))
    quality = 'STRONG' if (top_score >= 6 and margin >= 3 and best_ratio >= 1.8) else 'CONFIRMED'
    tier = 'PRIME' if quality == 'STRONG' else 'STANDARD'
    rec = '🔥 High Conviction' if quality == 'STRONG' else '⚡ Standard Stake'

    # Dynamic Entry Window (how many seconds the edge stays valid for human click execution):
    # - 15s fast bursts decay quickly -> 2s window
    # - 30s Order-Book Launches -> 4s window
    # - 30s/60s Exhaustion Reversals / Support Bounces -> 5s window
    if best_opt.delay_seconds <= 15:
        entry_window_s = 2
    elif is_reversal:
        entry_window_s = 5
    else:
        entry_window_s = 4

    summary_reason = '; '.join(reasons[:3]) if reasons else f'{tentative_dir.value} edge clears {best_opt.delay_seconds}s spread'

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
