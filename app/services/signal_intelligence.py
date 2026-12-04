"""Classic High Low (type=1, Zero Spread) Multi-Exchange Market Intelligence Service."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import time
from typing import Any

from app.core.config import get_settings
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import (
    BINANCE_TO_GAME_MARKET,
    DETRADE_TO_GAME_MARKET,
    SUPPORTED_SPREAD_PAIRS,
    get_pair_spec,
)
from app.integrations.market_data.base import BookTicker, DepthSnapshot
from app.integrations.market_data.composite_book import (
    composite_orderbook_service,
    compute_exp_weighted_obi,
)
from app.models.entities import SignalDirection
from app.services.market_data import MarketSnapshot, market_data_service
from app.signals.microstructure.features import calculate_obi_l5
from app.signals.spread_engine import (
    SPREAD_ENGINE_VERSION,
    SpreadDecision,
    SpreadFeatures,
    build_spread_features,
    evaluate_spread_signal,
)

settings = get_settings()
ENGINE_NAME = SPREAD_ENGINE_VERSION


def _binance_exp_obi(depth: DepthSnapshot | None, book: BookTicker) -> float:
    """Compute Binance Spot OBI using the same exp(-0.55k) + $1M cap formula as the other 5 venues."""
    if depth and depth.bids and depth.asks:
        bids = [(b.price, b.quantity) for b in depth.bids[:5]]
        asks = [(a.price, a.quantity) for a in depth.asks[:5]]
        mid, _, obi = compute_exp_weighted_obi(bids, asks)
        if mid > 0.0:
            return obi
    mid_top, _, obi_top = compute_exp_weighted_obi(
        [(book.best_bid_price, book.best_bid_qty)],
        [(book.best_ask_price, book.best_ask_qty)],
    )
    if mid_top > 0.0:
        return obi_top
    return calculate_obi_l5(depth, book)


@dataclass(frozen=True)
class IntelligenceResult:
    market: str                    # Binance symbol e.g. 'BTCUSDT'
    game_market: str               # BC.GAME Classic High Low pair e.g. 'BTC/USD'
    direction: SignalDirection
    quality: str
    reference_price: float | None
    market_snapshot: MarketSnapshot | None
    features: SpreadFeatures | None
    decision: SpreadDecision | None
    reason: str
    service_available: bool = True
    delay_seconds: int | None = None
    spread_value: float | None = None
    payout_pct: float | None = None
    target_price: float | None = None
    engine_details: dict[str, Any] | None = None


def _resolve_supported_pair(raw: str | None) -> str | None:
    if not raw:
        return settings.game_market
    cleaned = raw.strip().upper()
    if cleaned in SUPPORTED_SPREAD_PAIRS:
        return cleaned
    if cleaned in BINANCE_TO_GAME_MARKET:
        return BINANCE_TO_GAME_MARKET[cleaned]
    if cleaned in DETRADE_TO_GAME_MARKET:
        return DETRADE_TO_GAME_MARKET[cleaned]
    slash = cleaned.replace('-', '/')
    if slash in SUPPORTED_SPREAD_PAIRS:
        return slash
    return None


class SignalIntelligenceService:
    """Classic High Low (type=1, Zero Spread) multi-exchange order-book & exhaustion reversal scanner."""

    def __init__(self) -> None:
        self._scan_locks: dict[str, asyncio.Lock] = {p: asyncio.Lock() for p in SUPPORTED_SPREAD_PAIRS}
        self._last_results: dict[str, tuple[float, IntelligenceResult, bool]] = {}
        self._last_result: IntelligenceResult | None = None
        self._last_result_at: float = 0.0
        self._last_compute_duration_ms: int | None = None
        self._compute_count = 0
        self._cache_hit_count = 0

    def operational_status(self) -> dict[str, Any]:
        age_ms = None
        if self._last_result is not None:
            age_ms = max(0, int((time.monotonic() - self._last_result_at) * 1000))
        return {
            'engine': settings.strategy_version,
            'has_completed_scan': self._last_result is not None,
            'last_scan_available': (
                self._last_result.service_available if self._last_result is not None else None
            ),
            'last_compute_duration_ms': self._last_compute_duration_ms,
            'last_result_age_ms': age_ms,
            'compute_count': self._compute_count,
            'coalesced_cache_hits': self._cache_hit_count,
        }

    async def scan(self, pair_or_symbol: str | None = None, *, include_hot_pairs: bool = True) -> IntelligenceResult:
        game_market = _resolve_supported_pair(pair_or_symbol)
        if game_market is None:
            raw_str = (pair_or_symbol or '').upper()
            return IntelligenceResult(
                market=raw_str,
                game_market=raw_str,
                direction=SignalDirection.NO_TRADE,
                quality='UNAVAILABLE',
                reference_price=None,
                market_snapshot=None,
                features=None,
                decision=None,
                reason=f'Unsupported High Low pair: {raw_str}. Supported: {", ".join(SUPPORTED_SPREAD_PAIRS.keys())}.',
                service_available=False,
            )

        spec = get_pair_spec(game_market)
        coalesce_s = max(0.0, settings.signal_scan_coalesce_ms / 1000.0)
        cached = self._last_results.get(game_market)
        if cached is not None and coalesce_s > 0:
            cached_at, cached_res, cached_has_hot = cached
            if (
                cached_res.service_available
                and (time.monotonic() - cached_at) <= coalesce_s
                and (not include_hot_pairs or cached_has_hot or cached_res.direction != SignalDirection.NO_TRADE)
            ):
                self._cache_hit_count += 1
                return cached_res

        lock = self._scan_locks.setdefault(game_market, asyncio.Lock())
        async with lock:
            started = time.monotonic()
            result = await self._compute(game_market, spec.binance_symbol, include_hot_pairs=include_hot_pairs)
            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            now_m = time.monotonic()
            self._last_compute_duration_ms = elapsed_ms
            self._compute_count += 1
            self._last_result = result
            self._last_result_at = now_m
            self._last_results[game_market] = (now_m, result, include_hot_pairs)
            return result

    async def populate_hot_pairs(self, result: IntelligenceResult) -> IntelligenceResult:
        """Compute sibling hot_pairs once on the final NO_TRADE card (avoids 36x wasted work during watch loop)."""
        if not result.service_available or result.direction != SignalDirection.NO_TRADE:
            return result
        if result.quality in {'UNAVAILABLE', 'MARKET_CLOSED', 'PAYOUT_TOO_LOW'}:
            return result
        max_age = max(float(settings.market_data_max_age_seconds), 5.0)
        hot_pairs = await self._find_hot_pairs(exclude_pair=result.game_market, max_age=max_age)
        details = dict(result.engine_details or {})
        details['hot_pairs'] = hot_pairs
        return replace(result, engine_details=details)

    async def _compute(
        self,
        game_market: str,
        binance_symbol: str,
        *,
        include_hot_pairs: bool = True,
    ) -> IntelligenceResult:
        now_dt = datetime.now(timezone.utc)
        max_age = max(float(settings.market_data_max_age_seconds), 5.0)

        detrade_ms = detrade_observer.get_index_snapshot(game_market, max_age_seconds=max(6.0, max_age))
        # Ensure sub-second DeTrade Composite Index alignment on user scan even when WS is in REST fallback
        if not detrade_observer.connected:
            spec = get_pair_spec(game_market)
            tick_meta = detrade_observer.latest_ticks.get(spec.detrade_symbol)
            local_age = (
                time.monotonic() - float(tick_meta.get('received_monotonic', 0.0))
                if tick_meta
                else 999.0
            )
            if detrade_ms is None or local_age > 1.2:
                await detrade_observer.bootstrap_history(spec.detrade_symbol, seconds=10, timeout_seconds=0.9)
                now_dt = datetime.now(timezone.utc)
                detrade_ms = detrade_observer.get_index_snapshot(game_market, max_age_seconds=max(6.0, max_age))
        binance_ms = await market_data_service.microstructure_cache.get_snapshot(
            binance_symbol,
            max_book_age_seconds=max_age,
            max_depth_age_seconds=max_age + 2.0,
            trade_lookback_seconds=10.0,
            reference_time=None,
        )
        binance_books = await market_data_service.microstructure_cache.get_book_history(
            binance_symbol,
            lookback_seconds=65.0,
            reference_time=None,
        )
        binance_spot_snap = await market_data_service.cache.get_snapshot(
            binance_symbol,
            max_age_seconds=int(max_age) + 2,
        )
        candles = await market_data_service.get_cached_candles(binance_symbol)

        dt_book = detrade_ms.book_ticker if (detrade_ms and detrade_ms.is_fresh) else None
        bn_book = binance_ms.book_ticker if (binance_ms and binance_ms.is_fresh) else None
        if bn_book is None and binance_spot_snap and binance_spot_snap.fresh:
            bn_book = BookTicker(
                symbol=binance_symbol,
                best_bid_price=binance_spot_snap.price,
                best_bid_qty=10.0,
                best_ask_price=binance_spot_snap.price,
                best_ask_qty=10.0,
                event_time=binance_spot_snap.event_time,
                provider=binance_spot_snap.provider,
            )

        # If neither feed has warmed up yet, perform a quick non-blocking public bootstrap attempt
        if dt_book is None and bn_book is None:
            spec = get_pair_spec(game_market)
            await detrade_observer.bootstrap_history(spec.detrade_symbol, seconds=60)
            detrade_ms = detrade_observer.get_index_snapshot(game_market, max_age_seconds=10.0)
            dt_book = detrade_ms.book_ticker if detrade_ms else None

        if dt_book is None and bn_book is None:
            return IntelligenceResult(
                market=binance_symbol,
                game_market=game_market,
                direction=SignalDirection.NO_TRADE,
                quality='UNAVAILABLE',
                reference_price=None,
                market_snapshot=None,
                features=None,
                decision=None,
                reason=f'Live {game_market} market stream is warming up. Tap Scan again in a moment.',
                service_available=False,
            )

        bn_ticks = list(binance_ms.recent_ticks) if binance_ms else []
        if not bn_ticks:
            bn_ticks = await market_data_service.cache.get_recent_ticks(
                binance_symbol,
                lookback_seconds=max(15, settings.signal_trade_flow_lookback_seconds),
            )
        dt_ticks = list(detrade_ms.recent_ticks) if detrade_ms else []
        dt_bars = list(detrade_ms.bars_5s) if detrade_ms else []
        bn_bars = list(binance_ms.bars_5s) if binance_ms else []

        try:
            bn_depth = binance_ms.depth if (binance_ms and getattr(binance_ms, 'depth_is_fresh', True)) else None
            bn_obi_val = _binance_exp_obi(bn_depth, bn_book) if bn_book is not None else None
            comp_snap = composite_orderbook_service.get_snapshot(
                game_market,
                binance_spot_mid=(bn_book.mid_price if bn_book is not None else None),
                binance_spot_obi=bn_obi_val,
                max_age_seconds=max(3.5, max_age),
            )
            features = build_spread_features(
                game_market,
                detrade_book=dt_book,
                detrade_ticks=dt_ticks,
                detrade_bars=dt_bars,
                binance_book=bn_book,
                binance_depth=bn_depth,
                binance_ticks=bn_ticks,
                binance_bars=bn_bars,
                binance_books=binance_books,
                binance_candles=candles,
                composite_book=comp_snap,
                now=datetime.now(timezone.utc),
            )
        except Exception as exc:
            return IntelligenceResult(
                market=binance_symbol,
                game_market=game_market,
                direction=SignalDirection.NO_TRADE,
                quality='UNAVAILABLE',
                reference_price=None,
                market_snapshot=binance_spot_snap,
                features=None,
                decision=None,
                reason=f'{game_market} High Low feature calculation failed ({type(exc).__name__}).',
                service_available=False,
            )

        decision = evaluate_spread_signal(
            features,
            min_score=settings.signal_min_score,
            min_margin=settings.signal_min_margin,
            min_move_to_spread=settings.spread_min_move_ratio,
        )

        chosen = decision.selected_option
        payout = (
            chosen.odds_for_direction(decision.direction.value)
            if chosen and decision.direction in {SignalDirection.UP, SignalDirection.DOWN}
            else (chosen.high_odds_pct if chosen else None)
        )

        ref_snap = binance_spot_snap
        if ref_snap is None or dt_book is not None:
            active_book = dt_book or bn_book
            assert active_book is not None
            age = max(0.0, (now_dt - active_book.event_time).total_seconds())
            ref_snap = MarketSnapshot(
                symbol=binance_symbol,
                price=features.entry_price,
                event_time=active_book.event_time,
                provider=active_book.provider,
                age_seconds=round(age, 3),
                fresh=True,
                last_quantity=1.0,
                is_buyer_maker=None,
            )

        hot_pairs: list[str] = []
        if include_hot_pairs and decision.direction == SignalDirection.NO_TRADE and decision.quality not in {'MARKET_CLOSED', 'PAYOUT_TOO_LOW', 'UNAVAILABLE'}:
            hot_pairs = await self._find_hot_pairs(exclude_pair=game_market, max_age=max_age)

        details = {
            'engine': settings.strategy_version,
            'game_market': game_market,
            'analysis_pair': binance_symbol,
            'bull_score': decision.bull_score,
            'bear_score': decision.bear_score,
            'margin': decision.margin,
            'confidence_pct': decision.confidence_pct,
            'regime_label': decision.regime_label,
            'delay_seconds': chosen.delay_seconds if chosen else None,
            'spread_value': chosen.spread if chosen else None,
            'payout_pct': payout,
            'odds_source': chosen.source if chosen else None,
            'entry_price': decision.entry_price,
            'target_price': decision.target_price,
            'entry_window_seconds': decision.entry_window_seconds,
            'move_to_spread_ratio': round(decision.move_to_spread_ratio, 3),
            'relative_lead_bps': features.relative_lead_bps,
            'basis_dislocation_bps': features.basis_dislocation_bps,
            'obi_l5': features.obi_l5,
            'composite_obi': features.composite_obi,
            'futures_lead_bps': features.futures_lead_bps,
            'venue_agreement': features.venue_agreement,
            'fresh_venue_count': features.fresh_venue_count,
            'total_venue_count': features.total_venue_count,
            'fresh_venues': list(comp_snap.fresh_venues) if comp_snap else [],
            'armed_direction': decision.armed_direction,
            'armed_reason': decision.armed_reason,
            'armed_delay_seconds': decision.armed_delay_seconds,
            'armed_payout_pct': decision.armed_payout_pct,
            'tfi_5s': features.tfi_5s,
            'tfi_2s': features.tfi_2s,
            'dual_feed_synced': bool(dt_book is not None and bn_book is not None),
            'detrade_ws_connected': detrade_observer.connected,
            'hot_pairs': hot_pairs,
        }

        return IntelligenceResult(
            market=binance_symbol,
            game_market=game_market,
            direction=decision.direction,
            quality=decision.quality,
            reference_price=features.entry_price,
            market_snapshot=ref_snap,
            features=features,
            decision=decision,
            reason=decision.reason,
            service_available=True,
            delay_seconds=chosen.delay_seconds if chosen else None,
            spread_value=chosen.spread if chosen else None,
            payout_pct=payout,
            target_price=decision.target_price,
            engine_details=details,
        )

    async def _find_hot_pairs(self, *, exclude_pair: str, max_age: float) -> list[str]:
        """Fast in-memory peek across sibling pairs when a scan returns NO_TRADE (zero network I/O)."""
        hot: list[str] = []
        now_utc = datetime.now(timezone.utc)
        for pair_key, spec in SUPPORTED_SPREAD_PAIRS.items():
            if pair_key == exclude_pair:
                continue
            try:
                dt_ms = detrade_observer.get_index_snapshot(pair_key, max_age_seconds=max(6.0, max_age))
                bn_ms = await market_data_service.microstructure_cache.get_snapshot(
                    spec.binance_symbol,
                    max_book_age_seconds=max_age,
                    max_depth_age_seconds=max_age + 2.0,
                    trade_lookback_seconds=10.0,
                    reference_time=None,
                )
                dt_book = dt_ms.book_ticker if (dt_ms and dt_ms.is_fresh) else None
                bn_book = bn_ms.book_ticker if (bn_ms and bn_ms.is_fresh) else None
                if dt_book is None and bn_book is None:
                    continue
                bn_books = await market_data_service.microstructure_cache.get_book_history(
                    spec.binance_symbol,
                    lookback_seconds=65.0,
                    reference_time=None,
                )
                candles = await market_data_service.get_cached_candles(spec.binance_symbol)
                bn_depth = bn_ms.depth if (bn_ms and getattr(bn_ms, 'depth_is_fresh', True)) else None
                bn_obi_val = _binance_exp_obi(bn_depth, bn_book) if bn_book is not None else None
                comp_snap = composite_orderbook_service.get_snapshot(
                    pair_key,
                    binance_spot_mid=(bn_book.mid_price if bn_book is not None else None),
                    binance_spot_obi=bn_obi_val,
                    max_age_seconds=max(3.5, max_age),
                )
                feats = build_spread_features(
                    pair_key,
                    detrade_book=dt_book,
                    detrade_ticks=list(dt_ms.recent_ticks) if dt_ms else [],
                    detrade_bars=list(dt_ms.bars_5s) if dt_ms else [],
                    binance_book=bn_book,
                    binance_depth=bn_depth,
                    binance_ticks=list(bn_ms.recent_ticks) if bn_ms else [],
                    binance_bars=list(bn_ms.bars_5s) if bn_ms else [],
                    binance_books=bn_books,
                    binance_candles=candles,
                    composite_book=comp_snap,
                    now=now_utc,
                )
                dec = evaluate_spread_signal(
                    feats,
                    min_score=settings.signal_min_score,
                    min_margin=settings.signal_min_margin,
                    min_move_to_spread=settings.spread_min_move_ratio,
                )
                if dec.direction in {SignalDirection.UP, SignalDirection.DOWN}:
                    hot.append(pair_key)
            except Exception:
                continue
        return hot


signal_intelligence_service = SignalIntelligenceService()
