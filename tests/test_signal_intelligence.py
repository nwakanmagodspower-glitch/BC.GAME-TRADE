from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.integrations.market_data.base import BookTicker, DepthLevel, DepthSnapshot, MarketTick
from app.integrations.market_data.five_second_bar import FiveSecondBar
from app.models.entities import SignalDirection
from app.services import signal_intelligence
from app.services.signal_intelligence import ENGINE_NAME, SignalIntelligenceService


def _make_bars(base_price: float, step: float, count: int = 12) -> list[FiveSecondBar]:
    now_ts = int(datetime.now(timezone.utc).timestamp()) - count * 5
    bars: list[FiveSecondBar] = []
    price = base_price
    for i in range(count):
        open_p = price
        close_p = price + step
        high_p = max(open_p, close_p) + abs(step) * 0.5 + base_price * 0.0003
        low_p = min(open_p, close_p) - abs(step) * 0.5 - base_price * 0.0003
        bars.append(
            FiveSecondBar(
                bucket_ts=now_ts + i * 5,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=100.0,
                quote_volume=100.0 * close_p,
                trades_count=40,
                taker_buy_volume=75.0 if step >= 0 else 25.0,
                taker_sell_volume=25.0 if step >= 0 else 75.0,
                closed=True,
            )
        )
        price = close_p
    return bars


@pytest.mark.asyncio
async def test_signal_intelligence_scans_supported_spread_pairs_and_coalesces(monkeypatch):
    now = datetime.now(timezone.utc)
    service = SignalIntelligenceService()

    dt_book = BookTicker('SOL-USD', 68.5000, 1000.0, 68.5000, 1000.0, now, 'DETRADE_INDEX')
    dt_ticks = [
        MarketTick('SOL-USD', 68.4990, 10.0, now - timedelta(seconds=4), 'DETRADE_INDEX', False),
        MarketTick('SOL-USD', 68.5000, 10.0, now, 'DETRADE_INDEX', False),
    ]
    dt_bars = _make_bars(68.4950, 0.0008)
    dt_snap = SimpleNamespace(is_fresh=True, book_ticker=dt_book, recent_ticks=dt_ticks, bars_5s=dt_bars)

    bn_book = BookTicker('SOLUSDT', 68.5090, 5000.0, 68.5100, 1000.0, now, 'BINANCE_SPOT')
    bn_depth = DepthSnapshot(
        symbol='SOLUSDT',
        bids=(DepthLevel(68.5090, 6000.0), DepthLevel(68.5060, 4000.0)),
        asks=(DepthLevel(68.5100, 1200.0), DepthLevel(68.5130, 1000.0)),
        event_time=now,
        provider='BINANCE_SPOT',
    )
    bn_ticks = [
        MarketTick('SOLUSDT', 68.5010, 100.0, now - timedelta(seconds=16), 'BINANCE_SPOT', False),
        MarketTick('SOLUSDT', 68.5020, 120.0, now - timedelta(seconds=5), 'BINANCE_SPOT', False),
        MarketTick('SOLUSDT', 68.5030, 150.0, now - timedelta(seconds=3), 'BINANCE_SPOT', False),
        MarketTick('SOLUSDT', 68.5100, 250.0, now - timedelta(milliseconds=300), 'BINANCE_SPOT', False),
    ]
    bn_snap = SimpleNamespace(
        is_fresh=True,
        book_ticker=bn_book,
        depth=bn_depth,
        recent_ticks=bn_ticks,
        bars_5s=dt_bars,
    )

    monkeypatch.setattr(signal_intelligence.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: dt_snap)

    async def get_ms(*_a, **_k):
        return bn_snap

    async def get_spot(*_a, **_k):
        return None

    async def get_candles(*_a, **_k):
        return []

    monkeypatch.setattr(signal_intelligence.market_data_service.microstructure_cache, 'get_snapshot', get_ms)
    monkeypatch.setattr(signal_intelligence.market_data_service.cache, 'get_snapshot', get_spot)
    monkeypatch.setattr(signal_intelligence.market_data_service, 'get_cached_candles', get_candles)

    result = await service.scan('SOL/USD')
    assert result.service_available is True
    assert result.game_market == 'SOL/USD'
    assert result.market == 'SOLUSDT'
    assert result.direction == SignalDirection.UP
    assert result.delay_seconds in {15, 30}
    assert result.spread_value == 0.0
    assert result.target_price == pytest.approx(result.reference_price)

    # Immediate repeat scan hits coalescing cache
    second = await service.scan('SOLUSDT')
    assert second is result
    assert service.operational_status()['coalesced_cache_hits'] == 1


@pytest.mark.asyncio
async def test_unsupported_pair_returns_unavailable():
    service = SignalIntelligenceService()
    res = await service.scan('AVAX/USD')
    assert res.service_available is False
    assert res.direction == SignalDirection.NO_TRADE
    assert 'Unsupported' in res.reason


def test_operational_status_contains_only_engine_health_not_prediction():
    status = SignalIntelligenceService().operational_status()
    assert status['engine'] == ENGINE_NAME
    assert status['has_completed_scan'] is False
    assert 'direction' not in status
    assert 'bull_score' not in status
    assert 'bear_score' not in status
