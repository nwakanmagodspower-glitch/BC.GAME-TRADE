"""Quantitative Dual-Feed Sync & EV Breakout Engine for BC.Game / DeTrade High Low Spread."""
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

    def price_at(self, target_ts: float, bars: Sequence[FiveSecondBar], fallback: float) -> float:
        if self._ts:
            idx = bisect_right(self._ts, target_ts) - 1
            if idx >= 0:
                return self._prices[idx]
        if bars:
            # Each 5s bar spans [bucket_ts, bucket_ts + 5): close is at bucket_ts + 5, open is at bucket_ts.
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


def _build_series(
    books: Sequence[BookTicker],
    ticks: Sequence[MarketTick],
) -> _PriceSeries:
    """Prefer mid/microprice book history (zero bid-ask bounce on DOGE/XRP), falling back to trade ticks."""
    if len(books) >= 3:
        return _PriceSeries([(b.event_time.timestamp(), calculate_microprice(b)) for b in books if b.mid_price > 0])
    return _PriceSeries([(t.event_time.timestamp(), t.price) for t in ticks if t.price > 0])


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

    # Blend in bounce-free last-10s excursion so newly erupting breakouts aren't
    # suppressed by quiet bars from 90s ago, while dead chop after an old spike is dampened.
    prices_10s = series.prices_since(now_ts - 10.0)
    if len(prices_10s) >= 3:
        range_10s = max(prices_10s) - min(prices_10s)
        live_scaled = range_10s * math.sqrt(max(1.0, horizon_seconds / 10.0)) * 0.85
        if live_scaled > hist_move:
            return 0.45 * hist_move + 0.55 * live_scaled
        if live_scaled < hist_move * 0.45 and len(prices_10s) >= 8:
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
    """Measure instantaneous Binance vs DeTrade basis deviation relative to pre-impulse median basis."""
    if not bn_micro or not dt_price or dt_price <= 0:
        return 0.0
    if dt_ts is not None and abs(now_ts - dt_ts) > 4.0:
        return 0.0
    live_basis_bps = (bn_micro - dt_price) / dt_price * 10000.0
    if len(detrade_ticks) < 4 or len(bn_series) < 4:
        return 0.0

    # Prefer baseline ticks from [now - 30s, now - 2.5s] so the live impulse doesn't contaminate its own baseline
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

    dt_price = detrade_book.mid_price if detrade_book else None
    dt_ts = detrade_book.event_time.timestamp() if detrade_book else None
    bn_mid = binance_book.mid_price if binance_book else None
    bn_micro = calculate_microprice(binance_book) if binance_book else None

    entry_price = dt_price if (dt_price and dt_price > 0) else (bn_mid or 0.0)
    if entry_price <= 0:
        raise ValueError(f'No valid live price available for {norm_pair}')

    dual_synced = bool(
        dt_price
        and bn_micro
        and dt_ts is not None
        and abs(now_ts - dt_ts) <= 3.5
    )

    bn_series = _build_series(binance_books, binance_ticks)
    dt_series = _PriceSeries([(t.event_time.timestamp(), t.price) for t in detrade_ticks if t.price > 0])

    # Keep every return calculation strictly single-venue so static USDT/USD basis never leaks into d15/d30!
    use_binance_primary = bool(bn_micro and (len(bn_series) >= 3 or len(binance_bars) >= 4))
    if use_binance_primary:
        ref_now = bn_micro
        primary_series = bn_series
        primary_bars = binance_bars
    else:
        ref_now = dt_price if (dt_price and dt_price > 0) else entry_price
        primary_series = dt_series
        primary_bars = detrade_bars

    # Exact telescoping Cross-Exchange Lead-Lag (zero shifted-window artifact!):
    # lead = ret_BN(dt_ts - 3.0 -> now_ts) - ret_DT(dt_ts - 3.0 -> dt_ts)
    #      = [ret_BN(dt_ts-3 -> dt_ts) - ret_DT(dt_ts-3 -> dt_ts)] + ret_BN(dt_ts -> now_ts)
    relative_lead_bps = 0.0
    if bn_micro and dt_price and len(bn_series) > 0 and len(dt_series) > 0:
        anchor_dt = dt_ts if dt_ts is not None else now_ts
        if abs(now_ts - anchor_dt) <= 4.0:
            window_start = anchor_dt - 3.0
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

    # Fast 5s EMA trend (strictly independent of 1m macro trend — never double-counted)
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

    # Simultaneous 1-Minute Macro Candle Confluence (EMA-9 vs EMA-21 + RSI-14)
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

    # Realized spread-clearance excursion measured strictly against DeTrade settlement index bars/series
    bars_for_vol = detrade_bars if len(detrade_bars) >= 6 else binance_bars
    series_for_vol = dt_series if len(dt_series) >= 6 else primary_series
    r15 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 15, entry_price)
    r30 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 30, entry_price)
    r60 = _horizon_typical_move(bars_for_vol, series_for_vol, now_ts, 60, entry_price)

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
    )


def evaluate_spread_signal(
    features: SpreadFeatures,
    options: Sequence[SpreadContractOption] | None = None,
    *,
    min_score: int = 4,
    min_margin: int = 2,
    min_move_to_spread: float = 1.15,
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

    bull = 0
    bear = 0
    reasons: list[str] = []
    regime = 'Order-Flow Breakout'
    is_fast_surge = False
    is_reversal = False

    # 1. Dual-Feed Synchronization: Binance Lead + Normalized Basis Dislocation over DeTrade (up to +4 pts)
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
        bull += 3
        is_fast_surge = True
        reasons.append(f'Binance leads DeTrade index (+{features.relative_lead_bps:.2f} bps)')
        if features.basis_dislocation_bps >= 0.45:
            bull += 1
    elif lead_metric >= 0.30:
        bull += 2
        reasons.append(f'positive Binance lead (+{features.relative_lead_bps:.2f} bps)')
    elif lead_metric <= -0.80:
        bear += 3
        is_fast_surge = True
        reasons.append(f'Binance leads DeTrade downward ({features.relative_lead_bps:.2f} bps)')
        if features.basis_dislocation_bps <= -0.45:
            bear += 1
    elif lead_metric <= -0.30:
        bear += 2
        reasons.append(f'negative Binance lead ({features.relative_lead_bps:.2f} bps)')

    # 2. Order Book L5 Imbalance & Dual-Horizon Trade Flow Acceleration
    if features.obi_l5 >= 0.22:
        bull += 2
        reasons.append(f'strong buyer order-book depth (OBI {features.obi_l5:+.2f})')
    elif features.obi_l5 >= 0.10:
        bull += 1
    elif features.obi_l5 <= -0.22:
        bear += 2
        reasons.append(f'strong seller order-book depth (OBI {features.obi_l5:+.2f})')
    elif features.obi_l5 <= -0.10:
        bear += 1

    # Guard against absorbed flow where 2s TFI violently flips against 5s TFI
    tfi2 = features.tfi_2s
    if features.tfi_5s >= 0.28 and tfi2 > -0.20:
        bull += 2
        if tfi2 >= 0.35:
            is_fast_surge = True
        reasons.append(f'aggressive market buying ({int((features.tfi_5s + 1) * 50)}% buy flow)')
    elif features.tfi_5s >= 0.12 and tfi2 >= -0.10:
        bull += 1
    elif features.tfi_5s <= -0.28 and tfi2 < 0.20:
        bear += 2
        if tfi2 <= -0.35:
            is_fast_surge = True
        reasons.append(f'aggressive market selling ({int((1 - features.tfi_5s) * 50)}% sell flow)')
    elif features.tfi_5s <= -0.12 and tfi2 <= 0.10:
        bear += 1

    # 3. Multi-Horizon Momentum vs Snapback Exhaustion Defense
    overextended_pump_reversing = (
        features.delta_15s_bps >= 9.0
        and features.delta_2s_bps <= -0.80
        and features.tfi_5s <= 0.0
    )
    overextended_dump_bouncing = (
        features.delta_15s_bps <= -9.0
        and features.delta_2s_bps >= 0.80
        and features.tfi_5s >= 0.0
    )

    crowd_pct: float | None = None
    if features.crowd_up_ratio is not None:
        crowd_pct = features.crowd_up_ratio * 100.0 if features.crowd_up_ratio <= 1.0 else features.crowd_up_ratio

    if overextended_pump_reversing:
        is_reversal = True
        bear += 3
        bull = max(0, bull - 2)
        if crowd_pct is not None and crowd_pct >= 72.0:
            bear += 1
        regime = 'Exhaustion Reversal'
        reasons.append(f'overextended +{features.delta_15s_bps:.1f} bps spike reversing downward')
    elif overextended_dump_bouncing:
        is_reversal = True
        bull += 3
        bear = max(0, bear - 2)
        if crowd_pct is not None and crowd_pct <= 28.0:
            bull += 1
        regime = 'Support Bounce'
        reasons.append(f'oversold {features.delta_15s_bps:.1f} bps drop bouncing upward')
    else:
        if features.delta_5s_bps >= 1.20 and features.delta_2s_bps >= -0.20:
            bull += 2
            is_fast_surge = True
            reasons.append(f'accelerating 5s upward impulse (+{features.delta_5s_bps:.2f} bps)')
        elif features.delta_5s_bps >= 0.45:
            bull += 1
        elif features.delta_5s_bps <= -1.20 and features.delta_2s_bps <= 0.20:
            bear += 2
            is_fast_surge = True
            reasons.append(f'accelerating 5s downward impulse ({features.delta_5s_bps:.2f} bps)')
        elif features.delta_5s_bps <= -0.45:
            bear += 1

        if features.delta_15s_bps >= 1.80 and features.delta_30s_bps >= 1.50:
            bull += 2
            regime = 'Trend Continuation'
            reasons.append('aligned 15s & 30s bullish momentum')
        elif features.delta_15s_bps >= 0.70:
            bull += 1
        elif features.delta_15s_bps <= -1.80 and features.delta_30s_bps <= -1.50:
            bear += 2
            regime = 'Trend Continuation'
            reasons.append('aligned 15s & 30s bearish momentum')
        elif features.delta_15s_bps <= -0.70:
            bear += 1

        # 10-Second Wick Rejection Defense: do not chase breakouts that already pulled back >65% of their 10s range
        if features.range_10s_bps >= 1.20:
            if bull > bear and features.range_pos_10s < 0.35:
                bull = max(0, bull - 2)
            elif bear > bull and features.range_pos_10s > 0.65:
                bear = max(0, bear - 2)

    # 4. 5s + 1m Macro EMA/RSI Confluence & Laminar Efficiency
    if features.ema_trend == 'BULLISH':
        bull += 1
    elif features.ema_trend == 'BEARISH':
        bear += 1

    if features.macro_1m_bias == 'BULLISH':
        if bull >= bear and features.macro_rsi_14 < 76.0:
            bull += 1
        elif bear > bull and not is_reversal and features.macro_rsi_14 < 70.0:
            bear = max(0, bear - 1)
    elif features.macro_1m_bias == 'BEARISH':
        if bear >= bull and features.macro_rsi_14 > 24.0:
            bear += 1
        elif bull > bear and not is_reversal and features.macro_rsi_14 > 30.0:
            bull = max(0, bull - 1)

    if features.fractal_efficiency >= 0.55:
        if bull > bear and not is_reversal:
            bull += 1
            regime = 'Clean Breakout'
        elif bear > bull and not is_reversal:
            bear += 1
            regime = 'Clean Breakdown'
    elif features.fractal_efficiency < 0.22:
        bull = max(0, bull - 1)
        bear = max(0, bear - 1)

    # Sharp immediate counter-tick dampener
    if not overextended_dump_bouncing and features.delta_2s_bps <= -1.80 and bull > bear:
        bull = max(0, bull - 2)
    elif not overextended_pump_reversing and features.delta_2s_bps >= 1.80 and bear > bull:
        bear = max(0, bear - 2)

    margin = abs(bull - bear)
    tentative_dir = SignalDirection.UP if bull > bear else (SignalDirection.DOWN if bear > bull else SignalDirection.NO_TRADE)
    top_score = max(bull, bear)

    # 5. Calibrated Drift-Diffusion Win Probability & Net EV(T) Timer Selection (15s vs 30s vs 60s)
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
    dir_key = tentative_dir.value if tentative_dir != SignalDirection.NO_TRADE else 'UP'

    # Base directional z-edge from conviction score + margin
    base_alpha_z = 0.14 * max(0, top_score - 2) + 0.06 * max(0, margin - 1)

    for opt in avail_options:
        typ_move = _move_for_seconds(opt.delay_seconds)
        ratio = typ_move / opt.spread if opt.spread > 0 else 0.0
        payout_mult = opt.odds_for_direction(dir_key) / 100.0  # e.g. 1.15 for +115%

        # Horizon-regime alignment:
        # - 15s excels on sharp order-book / cross-exchange lead surges
        # - 30s excels on multi-bar Trend Continuation & Exhaustion Reversals (absorbs 2-3s click latency + higher odds)
        if opt.delay_seconds <= 15:
            horizon_mult = 1.08 if (is_fast_surge and not is_reversal) else 0.90
        elif opt.delay_seconds <= 30:
            horizon_mult = 1.10 if (is_reversal or regime == 'Trend Continuation' or not is_fast_surge) else 1.02
        else:
            horizon_mult = 0.92

        # Under conditional breakout diffusion: q65(|Z|) = 0.935 and breakout sigma_cond ≈ 1.5 * sigma_uncond -> 0.62 / ratio
        barrier_z_penalty = 1.0 / max(ratio, 0.20)
        z_net = (base_alpha_z * horizon_mult) - (0.62 * barrier_z_penalty)
        p_win = max(0.05, min(0.82, _norm_cdf(z_net)))
        ev = (p_win * payout_mult) - (1.0 - p_win)

        # Strictly prioritize options clearing min_move_to_spread; track best_rank separately from best_ev!
        rank = (100.0 + ev) if ratio >= min_move_to_spread else (ratio - 10.0)
        if rank > best_rank:
            best_rank = rank
            best_opt = opt
            best_ratio = ratio
            best_p_win = p_win
            best_ev = ev

    assert best_opt is not None

    # Gate 1: Spread Clearance Protection (Dead-Zone Defense)
    if best_ratio < min_move_to_spread:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='SPREAD_TOO_WIDE',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Spread Protection',
            reason=(
                f'Live {best_opt.delay_seconds}s volatility ({best_ratio:.2f}x spread) is too tight '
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

    # Gate 2: Directional Conviction Gate
    if tentative_dir == SignalDirection.NO_TRADE or top_score < min_score or margin < min_margin:
        return SpreadDecision(
            direction=SignalDirection.NO_TRADE,
            quality='HOLD / CHOP DETECTED',
            bull_score=bull,
            bear_score=bear,
            margin=margin,
            confidence_pct=50,
            regime_label='Balanced Order Flow',
            reason='Buyers and sellers are balanced right now; skipping until a clean directional impulse forms.',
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
    if best_ev < 0.02:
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
    raw_conf = 80 + min(10, (top_score - min_score) * 2 + (margin - min_margin) * 2) + (3 if best_ratio >= 2.5 else 0) + sync_bonus
    confidence_pct = max(84, min(96, raw_conf))
    quality = 'STRONG' if (top_score >= 6 and margin >= 3 and best_ratio >= 1.8) else 'CONFIRMED'
    tier = 'PRIME' if quality == 'STRONG' else 'STANDARD'
    rec = '🔥 High Conviction' if quality == 'STRONG' else '⚡ Standard Stake'

    summary_reason = '; '.join(reasons[:3]) if reasons else f'{tentative_dir.value} momentum clears {best_opt.delay_seconds}s spread'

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
    )
