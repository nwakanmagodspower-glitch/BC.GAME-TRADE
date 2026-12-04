from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.integrations.market_data.base import BookTicker
from app.models.entities import Signal, SignalDirection, SignalStatus
from app.services import signal_lifecycle
from app.services.market_data import MarketSnapshot, market_data_service
from app.services.signal_lifecycle import SignalLifecycleService


class DummyDB:
    def commit(self):
        pass

    def refresh(self, obj):
        pass


@pytest.mark.asyncio
async def test_detrade_index_settles_up_win_only_when_clearing_spread_barrier(monkeypatch):
    now = datetime.now(timezone.utc)
    expiry = now - timedelta(milliseconds=400)

    # 1. Close clears Start + Spread (100.0 + 7.0 = 107.0) => WIN
    win_sig = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        market='BTC/USD',
        strategy_version='SPREAD_BREAKOUT_V1',
        reference_entry_price=100.0,
        spread_value=7.0,
        expiry_at=expiry,
    )
    win_book = BookTicker('BTC-USD', 107.5, 1.0, 107.5, 1.0, now, 'DETRADE_INDEX')
    monkeypatch.setattr(
        signal_lifecycle.detrade_observer,
        'get_index_snapshot',
        lambda *_a, **_k: SimpleNamespace(book_ticker=win_book),
    )
    res_win = await SignalLifecycleService(DummyDB()).settle_if_due(win_sig, now=now)
    assert res_win.status == SignalStatus.WIN
    assert res_win.reference_expiry_price == 107.5

    # 2. Close moves UP (+4.0) but fails to break Spread (+7.0) => LOSS (dead-zone)
    deadzone_sig = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        market='BTC/USD',
        strategy_version='SPREAD_BREAKOUT_V1',
        reference_entry_price=100.0,
        spread_value=7.0,
        expiry_at=expiry,
    )
    dz_book = BookTicker('BTC-USD', 104.0, 1.0, 104.0, 1.0, now, 'DETRADE_INDEX')
    monkeypatch.setattr(
        signal_lifecycle.detrade_observer,
        'get_index_snapshot',
        lambda *_a, **_k: SimpleNamespace(book_ticker=dz_book),
    )
    res_loss = await SignalLifecycleService(DummyDB()).settle_if_due(deadzone_sig, now=now)
    assert res_loss.status == SignalStatus.LOSS
    assert res_loss.reference_expiry_price == 104.0


@pytest.mark.asyncio
async def test_external_price_move_never_guesses_spread_win_or_loss(monkeypatch):
    now = datetime.now(timezone.utc)
    expiry = now - timedelta(milliseconds=500)
    monkeypatch.setattr(signal_lifecycle.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: None)

    async def snapshot(*args, **kwargs):
        return MarketSnapshot('BTCUSDT', 120.0, now, 'BINANCE_SPOT', 0.1, True, 1.0, None)

    monkeypatch.setattr(market_data_service.cache, 'get_snapshot', snapshot)

    sig = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        market='BTC/USD',
        strategy_version='SPREAD_BREAKOUT_V1',
        decision_reason='Original strategy rationale',
        reference_entry_price=100.0,
        spread_value=7.0,
        expiry_at=expiry,
    )
    # Inside the 5s settlement window: must remain ACTIVE waiting for DeTrade (never guess or expire early)
    waiting = await SignalLifecycleService(DummyDB()).settle_if_due(sig, now=now)
    assert waiting.status == SignalStatus.ACTIVE

    # Once the settlement window elapses without DeTrade close: expire with diagnostic sample, never guess WIN/LOSS
    past_deadline = expiry + timedelta(seconds=max(2, signal_lifecycle.settings.signal_settlement_window_seconds) + 1)
    result = await SignalLifecycleService(DummyDB()).settle_if_due(sig, now=past_deadline)
    assert result.status == SignalStatus.EXPIRED
    assert result.reference_expiry_price == 120.0
    assert result.decision_reason == 'Original strategy rationale'
    assert 'no WIN or LOSS was guessed' in result.status_reason
