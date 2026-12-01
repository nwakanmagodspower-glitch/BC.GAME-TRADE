from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.entities import BCGameRound, SignalDirection, SignalStatus
from app.services.market_data import MarketSnapshot
from app.services.signal_intelligence import ENGINE_NAME, IntelligenceResult
from app.services.signal_records import SignalRecordService


def _make_result(direction: SignalDirection, pair: str = 'XRP/USD') -> IntelligenceResult:
    now = datetime.now(timezone.utc)
    snap = MarketSnapshot('XRPUSDT', 2.4500, now, 'DETRADE_INDEX', 0.1, True, 1.0, None)
    decision = SimpleNamespace(
        confidence_pct=91,
        to_dict=lambda: {
            'direction': direction.value,
            'quality': 'STRONG' if direction != SignalDirection.NO_TRADE else 'HOLD / CHOP DETECTED',
            'confidence_pct': 91,
            'delay_seconds': 15,
            'spread': 0.0001,
            'payout_pct': 92.0,
        },
    )
    return IntelligenceResult(
        market='XRPUSDT',
        game_market=pair,
        direction=direction,
        quality='STRONG' if direction != SignalDirection.NO_TRADE else 'HOLD / CHOP DETECTED',
        reference_price=2.4500,
        market_snapshot=snap,
        features=None,
        decision=decision,
        reason='Binance leads DeTrade index (+1.10 bps)',
        service_available=True,
        delay_seconds=15,
        spread_value=0.0001,
        payout_pct=92.0,
        target_price=2.4501 if direction == SignalDirection.UP else (2.4499 if direction == SignalDirection.DOWN else None),
        engine_details={'engine': ENGINE_NAME},
    )


def test_directional_spread_scan_persists_active_contract_fields_without_round_row():
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        service = SignalRecordService(db)
        sig = service.record_scan(_make_result(SignalDirection.UP), requested_by_user_id=10)
        assert sig.product == 'BC_HIGH_LOW_SPREAD'
        assert sig.market == 'XRP/USD'
        assert sig.status == SignalStatus.ACTIVE
        assert sig.strategy_version == ENGINE_NAME
        assert sig.delay_seconds == 15
        assert sig.spread_value == pytest.approx(0.0001)
        assert sig.payout_pct == pytest.approx(92.0)
        assert sig.target_price == pytest.approx(2.4501)
        assert sig.bcgame_round_id is None
        assert db.scalar(select(func.count(BCGameRound.id))) == 0


def test_no_trade_spread_scan_persists_no_trade_status():
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        sig = SignalRecordService(db).record_scan(_make_result(SignalDirection.NO_TRADE))
        assert sig.status == SignalStatus.NO_TRADE
        assert sig.entry_at is None
        assert sig.expiry_at is None
        assert sig.reference_entry_price is None
