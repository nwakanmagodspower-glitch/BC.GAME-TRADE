"""Dedicated tests for High/Low Spread registry, breakout engine, pair switcher, and /spread_status."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot import handlers, spread_status_handler
from app.core.database import Base
from app.integrations.detrade_spread import SpreadOddsRegistry
from app.models.entities import SignalDirection, User, UserStatus
from app.signals.spread_engine import SpreadFeatures, evaluate_spread_signal


def test_spread_odds_registry_updates_live_spread_and_filters_sub_15s_options():
    reg = SpreadOddsRegistry()
    # 5s option should be filtered out from bot recommendations due to Telegram->BC.Game switching latency
    reg.update_odds_item({'symbol': 'XRP-USD', 'delaySeconds': 5, 'spread': 0.0001, 'highOdds': 0.85, 'lowOdds': 0.85, 'status': 1})
    reg.update_odds_item({'symbol': 'XRP-USD', 'delaySeconds': 15, 'spread': 0.00012, 'highOdds': 0.94, 'lowOdds': 0.94, 'status': 1})
    reg.update_odds_item({'symbol': 'XRP-USD', 'delaySeconds': 30, 'spread': 0.00022, 'highOdds': 1.15, 'lowOdds': 1.15, 'status': 1})

    opts = reg.get_options_for_pair('XRP/USD')
    delays = [o.delay_seconds for o in opts]
    assert 5 not in delays
    assert delays == [15, 30]
    assert opts[0].spread == pytest.approx(0.00012)
    assert opts[0].high_odds_pct == pytest.approx(94.0)
    assert opts[1].high_odds_pct == pytest.approx(115.0)

    # Market suspension sets pair closed
    reg.update_symbol_status({'symbol': 'XRP-USD', 'status': 0})
    assert reg.get_options_for_pair('XRP/USD') == []


def test_evaluate_spread_signal_detects_binance_lead_breakout_up_and_selects_optimal_timer():
    features = SpreadFeatures(
        game_market='XRP/USD',
        binance_symbol='XRPUSDT',
        entry_price=2.4500,
        binance_mid=2.4505,
        binance_microprice=2.4506,
        detrade_price=2.4500,
        relative_lead_bps=1.15,   # +3 bull
        obi_l5=0.31,              # +2 bull
        tfi_5s=0.42,              # +2 bull
        delta_2s_bps=0.90,
        delta_5s_bps=1.60,        # +2 bull
        delta_15s_bps=2.20,
        delta_30s_bps=2.80,       # +2 bull
        fractal_efficiency=0.68,  # +1 bull
        ema_trend='BULLISH',      # +1 bull
        realized_15s_move=0.00045,  # 4.5x 0.0001 spread
        realized_30s_move=0.00060,  # 3.0x 0.0002 spread
        realized_60s_move=0.00080,
        crowd_up_ratio=0.54,
    )
    decision = evaluate_spread_signal(features)
    assert decision.direction == SignalDirection.UP
    assert decision.quality == 'STRONG'
    assert decision.selected_option is not None
    assert decision.selected_option.delay_seconds in {15, 30}
    assert decision.target_price == pytest.approx(2.4500 + decision.selected_option.spread)
    assert decision.confidence_pct >= 88


def test_evaluate_spread_signal_catches_overextended_spike_exhaustion_reversal_down():
    features = SpreadFeatures(
        game_market='SOL/USD',
        binance_symbol='SOLUSDT',
        entry_price=185.00,
        binance_mid=184.95,
        binance_microprice=184.94,
        detrade_price=185.00,
        relative_lead_bps=-0.95,  # +3 bear
        obi_l5=-0.26,             # +2 bear
        tfi_5s=-0.35,             # +2 bear
        delta_2s_bps=-1.20,       # already snapping back down
        delta_5s_bps=2.0,
        delta_15s_bps=11.5,       # overextended +11.5 bps spike
        delta_30s_bps=10.0,
        fractal_efficiency=0.60,
        ema_trend='NEUTRAL',
        realized_15s_move=0.035,
        realized_30s_move=0.055,
        realized_60s_move=0.080,
        crowd_up_ratio=0.72,
    )
    decision = evaluate_spread_signal(features)
    assert decision.direction == SignalDirection.DOWN
    assert decision.selected_option is not None
    assert decision.target_price == pytest.approx(185.00 - decision.selected_option.spread)


@pytest.mark.asyncio
async def test_pair_select_callback_locks_user_pair(monkeypatch):
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(handlers, 'SessionLocal', Session)

    with Session() as db:
        db.add(User(telegram_user_id=321, status=UserStatus.APPROVED, first_name='Trader'))
        db.commit()

    query = SimpleNamespace(
        from_user=SimpleNamespace(id=321, username='trader', first_name='Trader'),
        data='pair:select:SOL/USD',
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await handlers.pair_select_callback(SimpleNamespace(callback_query=query), SimpleNamespace())

    with Session() as db:
        saved = db.query(User).filter_by(telegram_user_id=321).one()
        assert saved.preferred_pair == 'SOL/USD'

    query.edit_message_text.assert_called_once()
    assert 'SOL/USD' in query.edit_message_text.call_args[0][0]


@pytest.mark.asyncio
async def test_spread_status_owner_command_outputs_live_pair_matrix(monkeypatch):
    monkeypatch.setattr(spread_status_handler.settings, 'owner_telegram_id', 7994329706)
    sent: list[str] = []

    class Chat:
        type = 'private'
        id = 7994329706

        async def send_message(self, text: str):
            sent.append(text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=7994329706),
        effective_chat=Chat(),
    )
    await spread_status_handler.spread_status_command(update, SimpleNamespace())
    assert len(sent) == 1
    assert 'BCGAME HIGH/LOW SPREAD STATUS' in sent[0]
    assert 'BTC/USD' in sent[0]
    assert 'XRP/USD' in sent[0]
