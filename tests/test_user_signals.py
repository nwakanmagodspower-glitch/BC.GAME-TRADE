from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.entities import Signal, SignalDirection, SignalStatus, User, UserStatus
from app.services import user_signals
from app.services.market_data import MarketSnapshot
from app.services.signal_intelligence import ENGINE_NAME, IntelligenceResult
from app.services.user_signals import UserSignalService


def approved_session():
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    user = User(telegram_user_id=99, status=UserStatus.APPROVED)
    db.add(user)
    db.commit()
    db.refresh(user)
    return db, user


def _live_intelligence(pair: str, direction: SignalDirection = SignalDirection.UP) -> IntelligenceResult:
    now = datetime.now(timezone.utc)
    snap = MarketSnapshot('BTCUSDT', 95000.0, now, 'DETRADE_INDEX', 0.1, True, 1.0, None)
    decision = SimpleNamespace(
        confidence_pct=90,
        to_dict=lambda: {'direction': direction.value, 'quality': 'CONFIRMED', 'confidence_pct': 90},
    )
    return IntelligenceResult(
        market='XRPUSDT' if pair == 'XRP/USD' else 'BTCUSDT',
        game_market=pair,
        direction=direction,
        quality='CONFIRMED',
        reference_price=2.45 if pair == 'XRP/USD' else 95000.0,
        market_snapshot=snap,
        features=None,
        decision=decision,
        reason='breakout qualified',
        service_available=True,
        delay_seconds=30,
        spread_value=0.0002 if pair == 'XRP/USD' else 7.0,
        payout_pct=115.0,
        target_price=2.4502 if pair == 'XRP/USD' else 95007.0,
        engine_details={'engine': ENGINE_NAME},
    )


@pytest.mark.asyncio
async def test_paper_mode_never_issues_actionable_user_signal(monkeypatch):
    monkeypatch.setattr(user_signals.settings, 'signal_mode', 'PAPER')
    result = await UserSignalService(None).request_scan(1)
    assert result.available is False
    assert result.signal is None
    assert 'PAPER' in result.reason


@pytest.mark.asyncio
async def test_unlimited_concurrent_active_spread_signals_allowed_for_same_user(monkeypatch):
    db, user = approved_session()
    monkeypatch.setattr(user_signals.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(user_signals.settings, 'signals_enabled', True)
    monkeypatch.setattr(user_signals.settings, 'signal_user_cooldown_seconds', 0.0)

    async def fake_scan(pair):
        return _live_intelligence(pair, SignalDirection.UP)

    monkeypatch.setattr(user_signals.signal_intelligence_service, 'scan', fake_scan)

    try:
        svc = UserSignalService(db)
        # Default pair is BTC/USD
        assert svc.get_user_pair(user) == 'BTC/USD'

        res1 = await svc.request_scan(user.id)
        res2 = await svc.request_scan(user.id)
        res3 = await svc.request_scan(user.id)

        assert res1.available and res1.signal is not None
        assert res2.available and res2.signal is not None
        assert res3.available and res3.signal is not None
        assert res1.signal.status == SignalStatus.ACTIVE
        assert res2.signal.status == SignalStatus.ACTIVE
        assert res3.signal.status == SignalStatus.ACTIVE

        active_count = db.scalar(
            select(func.count(Signal.id)).where(
                Signal.requested_by_user_id == user.id,
                Signal.status == SignalStatus.ACTIVE,
            )
        )
        assert active_count == 3
    finally:
        db.close()


@pytest.mark.asyncio
async def test_user_pair_selection_persists_and_routes_scans_to_selected_pair(monkeypatch):
    db, user = approved_session()
    monkeypatch.setattr(user_signals.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(user_signals.settings, 'signals_enabled', True)
    monkeypatch.setattr(user_signals.settings, 'signal_user_cooldown_seconds', 0.0)

    scanned_pairs: list[str] = []

    async def fake_scan(pair):
        scanned_pairs.append(pair)
        return _live_intelligence(pair, SignalDirection.DOWN)

    monkeypatch.setattr(user_signals.signal_intelligence_service, 'scan', fake_scan)

    try:
        svc = UserSignalService(db)
        locked = svc.set_user_pair(user, 'SOL/USD')
        assert locked == 'SOL/USD'
        assert svc.get_user_pair(user) == 'SOL/USD'

        res = await svc.request_scan(user.id)
        assert res.available is True
        assert scanned_pairs == ['SOL/USD']
        assert res.signal.market == 'SOL/USD'

        # Low-payout pairs (XRP, DOGE, ETH) are strictly rejected on Classic High Low
        with pytest.raises(ValueError):
            svc.set_user_pair(user, 'XRP/USD')
        with pytest.raises(ValueError):
            svc.set_user_pair(user, 'ETH/USD')
    finally:
        db.close()


@pytest.mark.asyncio
async def test_watch_window_catches_breakout_trigger_after_initial_no_trade(monkeypatch):
    db, user = approved_session()
    monkeypatch.setattr(user_signals.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(user_signals.settings, 'signals_enabled', True)
    monkeypatch.setattr(user_signals.settings, 'signal_user_cooldown_seconds', 0.0)
    monkeypatch.setattr(user_signals.settings, 'signal_watch_poll_seconds', 0.30)

    calls = 0

    async def fake_scan(pair):
        nonlocal calls
        calls += 1
        if calls < 3:
            return _live_intelligence(pair, SignalDirection.NO_TRADE)
        return _live_intelligence(pair, SignalDirection.UP)

    monkeypatch.setattr(user_signals.signal_intelligence_service, 'scan', fake_scan)

    try:
        svc = UserSignalService(db)
        res = await svc.request_scan(user.id, watch_seconds=2.0)
        assert res.available is True
        assert res.signal is not None
        assert res.signal.direction == SignalDirection.UP
        assert calls == 3
    finally:
        db.close()
