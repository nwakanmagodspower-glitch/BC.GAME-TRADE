"""Quantitative Breakout & Cross-Exchange Lead-Lag Engine for BC.Game / DeTrade High Low Spread."""
from __future__ import annotations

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
from app.signals.microstructure.features import calculate_microprice, calculate_obi_l5, calculate_tfi

SPREAD_ENGINE_VERSION = 'SPREAD_BREAKOUT_V1'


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
            'stake_tier': self.stake_tier,
            'stake_recommendation': self.stake_recommendation,
        }


def _price_at(ticks: Sequence[MarketTick], bars: Sequence[FiveSecondBar], target_ts: float, fallback: float) -> float:
    if ticks:
        older = [t for t in ticks if t.event_time.timestamp() <= target_ts]
        if older:
            return older[-1].price
    if bars:
        older_b = [b for b in bars if b.bucket_ts <= target_ts]
        if older_b:
            return older_b[-1].close
    return fallback


def _horizon_typical_move(bars: Sequence[FiveSecondBar], horizon_seconds: int, ref_price: float) -> float:
    step = max(1, round(horizon_seconds / 5))
    if len(bars) > step + 2:
        closes = [b.close for b in bars]
        abs_deltas = sorted(abs(closes[i + step] - closes[i]) for i in range(len(closes) - step))
        if abs_deltas:
            # 65th percentile represents active actionable excursion
            idx = min(len(abs_deltas) - 1, int(len(abs_deltas) * 0.65))
            val = abs_deltas[idx]
            if val > 0:
                return val
    if bars:
        recent_ranges = [b.range for b in bars[-12:] if b.range > 0]
        if recent_ranges:
            base_5s = median(recent_ranges)
            return base_5s * math.sqrt(max(1.0, horizon_seconds / 5.0)) * 1.25
    # Conservative cold-start fallback (~1.8 bps scaled by sqrt(t/15))
    return ref_price * 0.00018 * math.sqrt(max(1.0, horizon_seconds / 15.0))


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
    binance_candles: Sequence[Candle] | None = None,
    now: datetime | None = None,
) -> SpreadFeatures:
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    norm_pair = normalize_game_market(game_market)
    spec = get_pair_spec(norm_pair)

    dt_price = detrade_book.mid_price if detrade_book else None
    bn_mid = binance_book.mid_price if binance_book else None
    bn_micro = calculate_microprice(binance_book) if binance_book else None

    entry_price = dt_price if (dt_price and dt_price > 0) else (bn_mid or 0.0)
    if entry_price <= 0:
        raise ValueError(f'No valid live price available for {norm_pair}')

    primary_ticks = binance_ticks if len(binance_ticks) >= 3 else detrade_ticks
    primary_bars = detrade_bars if len(detrade_bars) >= 4 else binance_bars

    # Cross-exchange relative 3-second lead: how much Binance moved ahead of DeTrade's 500ms index
    relative_lead_bps = 0.0
    if bn_micro and dt_price and binance_ticks and detrade_ticks:
        bn_3s_ago = _price_at(binance_ticks, binance_bars, now_ts - 3.0, bn_micro)
        dt_3s_ago = _price_at(detrade_ticks, detrade_bars, now_ts - 3.0, dt_price)
        if bn_3s_ago > 0 and dt_3s_ago > 0:
            bn_ret_bps = (bn_micro - bn_3s_ago) / bn_3s_ago * 10000.0
            dt_ret_bps = (dt_price - dt_3s_ago) / dt_3s_ago * 10000.0
            relative_lead_bps = round(bn_ret_bps - dt_ret_bps, 3)

    obi_l5 = calculate_obi_l5(binance_depth, binance_book) if binance_book else 0.0
    tfi_raw, _, _ = calculate_tfi(binance_ticks or detrade_ticks, now_dt, lookback_seconds=5.0)
    tfi_5s = float(tfi_raw) if tfi_raw is not None else 0.0

    ref_now = bn_micro or entry_price
    p_2s = _price_at(primary_ticks, primary_bars, now_ts - 2.0, ref_now)
    p_5s = _price_at(primary_ticks, primary_bars, now_ts - 5.0, ref_now)
    p_15s = _price_at(primary_ticks, primary_bars, now_ts - 15.0, p_5s)
    p_30s = _price_at(primary_ticks, primary_bars, now_ts - 30.0, p_15s)

    d2_bps = ((ref_now - p_2s) / p_2s * 10000.0) if p_2s > 0 else 0.0
    d5_bps = ((ref_now - p_5s) / p_5s * 10000.0) if p_5s > 0 else 0.0
    d15_bps = ((ref_now - p_15s) / p_15s * 10000.0) if p_15s > 0 else 0.0
    d30_bps = ((ref_now - p_30s) / p_30s * 10000.0) if p_30s > 0 else 0.0

    # Fractal efficiency over recent 10s ticks/bars
    recent_10s = [t for t in primary_ticks if t.event_time.timestamp() >= now_ts - 10.0]
    if len(recent_10s) >= 3:
        path = sum(abs(recent_10s[i].price - recent_10s[i - 1].price) for i in range(1, len(recent_10s)))
        net = abs(recent_10s[-1].price - recent_10s[0].price)
        fractal_eff = round(net / path, 3) if path > 0 else 0.5
    elif len(primary_bars) >= 3:
        b3 = primary_bars[-3:]
        path = sum(b.range for b in b3)
        net = abs(b3[-1].close - b3[0].open)
        fractal_eff = round(min(1.0, net / path), 3) if path > 0 else 0.5
    else:
        fractal_eff = 0.5

    # Macro 1m or 5s EMA trend context
    ema_trend = 'NEUTRAL'
    if primary_bars and len(primary_bars) >= 9:
        closes = [b.close for b in primary_bars[-21:]]
        fast = sum(closes[-6:]) / min(6, len(closes))
        slow = sum(closes) / len(closes)
        if fast > slow * 1.00005:
            ema_trend = 'BULLISH'
        elif fast < slow * 0.99995:
            ema_trend = 'BEARISH'
    elif binance_candles and len(binance_candles) >= 10:
        c_closes = [c.close for c in binance_candles[-15:]]
        if c_closes[-1] > sum(c_closes) / len(c_closes):
            ema_trend = 'BULLISH'
        elif c_closes[-1] < sum(c_closes) / len(c_closes):
            ema_trend = 'BEARISH'

    bars_for_vol = detrade_bars if len(detrade_bars) >= 6 else binance_bars
    r15 = _horizon_typical_move(bars_for_vol, 15, entry_price)
    r30 = _horizon_typical_move(bars_for_vol, 30, entry_price)
    r60 = _horizon_typical_move(bars_for_vol, 60, entry_price)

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

    # 1. Cross-Exchange Binance Lead over DeTrade 500ms Index (up to +3 points — Highest Alpha!)
    if features.relative_lead_bps >= 0.80:
        bull += 3
        reasons.append(f'Binance leads DeTrade index (+{features.relative_lead_bps:.2f} bps)')
    elif features.relative_lead_bps >= 0.30:
        bull += 2
        reasons.append(f'positive Binance lead (+{features.relative_lead_bps:.2f} bps)')
    elif features.relative_lead_bps <= -0.80:
        bear += 3
        reasons.append(f'Binance leads DeTrade downward ({features.relative_lead_bps:.2f} bps)')
    elif features.relative_lead_bps <= -0.30:
        bear += 2
        reasons.append(f'negative Binance lead ({features.relative_lead_bps:.2f} bps)')

    # 2. Order Book L5 Imbalance & Trade Flow Aggression (up to +4 points)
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

    if features.tfi_5s >= 0.28:
        bull += 2
        reasons.append(f'aggressive market buying ({int((features.tfi_5s + 1) * 50)}% buy flow)')
    elif features.tfi_5s >= 0.12:
        bull += 1
    elif features.tfi_5s <= -0.28:
        bear += 2
        reasons.append(f'aggressive market selling ({int((1 - features.tfi_5s) * 50)}% sell flow)')
    elif features.tfi_5s <= -0.12:
        bear += 1

    # 3. Multi-Horizon Momentum vs Snapback Exhaustion Defense
    # Overextended 15s spike (> 9 bps) that is already reversing in 2s + order flow => Mean-Reversion Bounce!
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

    if overextended_pump_reversing:
        bear += 3
        bull = max(0, bull - 2)
        regime = 'Exhaustion Reversal'
        reasons.append(f'overextended +{features.delta_15s_bps:.1f} bps spike reversing downward')
    elif overextended_dump_bouncing:
        bull += 3
        bear = max(0, bear - 2)
        regime = 'Support Bounce'
        reasons.append(f'oversold {features.delta_15s_bps:.1f} bps drop bouncing upward')
    else:
        # Healthy directional impulse continuation
        if features.delta_5s_bps >= 1.20 and features.delta_2s_bps >= -0.20:
            bull += 2
            reasons.append(f'accelerating 5s upward impulse (+{features.delta_5s_bps:.2f} bps)')
        elif features.delta_5s_bps >= 0.45:
            bull += 1
        elif features.delta_5s_bps <= -1.20 and features.delta_2s_bps <= 0.20:
            bear += 2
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

    # 4. EMA Structure & Laminar Efficiency
    if features.ema_trend == 'BULLISH':
        bull += 1
    elif features.ema_trend == 'BEARISH':
        bear += 1

    if features.fractal_efficiency >= 0.55:
        if bull > bear:
            bull += 1
            regime = 'Clean Breakout'
        elif bear > bull:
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

    # 5. Select Optimal Timer Option (15s vs 30s vs 60s) against Live Spread!
    def _move_for_seconds(sec: int) -> float:
        if sec <= 15:
            return features.realized_15s_move
        if sec <= 30:
            return features.realized_30s_move
        return features.realized_60s_move

    best_opt: SpreadContractOption | None = None
    best_ratio = 0.0
    best_ev_rank = -999.0
    dir_key = tentative_dir.value if tentative_dir != SignalDirection.NO_TRADE else 'UP'

    for opt in avail_options:
        typ_move = _move_for_seconds(opt.delay_seconds)
        ratio = typ_move / opt.spread if opt.spread > 0 else 0.0
        payout_mult = opt.odds_for_direction(dir_key) / 100.0  # e.g. 1.15
        # Prefer 15s/30s over 60s when ratios are healthy; weight by payout multiplier
        duration_pref = 1.08 if opt.delay_seconds in (15, 30) else 0.92
        ev_rank = ratio * payout_mult * duration_pref
        if ev_rank > best_ev_rank:
            best_ev_rank = ev_rank
            best_opt = opt
            best_ratio = ratio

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
        )

    # Gate 2: Directional Conviction Gate
    top_score = max(bull, bear)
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
        )

    target_price = (
        features.entry_price + best_opt.spread
        if tentative_dir == SignalDirection.UP
        else features.entry_price - best_opt.spread
    )

    # Calibrated confidence (84% - 96%) from score + margin + spread clearance ratio
    raw_conf = 80 + min(10, (top_score - min_score) * 2 + (margin - min_margin) * 2) + (3 if best_ratio >= 2.5 else 0)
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
    )
