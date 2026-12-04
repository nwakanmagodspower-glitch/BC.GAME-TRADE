"""Dedicated tests for Classic High Low (type=1, Zero Spread) upgrades:
- Multi-exchange CompositeOrderBookService (exp weighting, $1M cap, outlier/crossed filtering, 3s futures lead)
- Zero-spread payout gating (<75% PAYOUT_TOO_LOW, weak BTC 1m +75% skipped unless extreme edge)
- Calm BTC 2m (+80%, 10s entry window) selection on Macro 3m Reversal with real order-book absorption
- Single-exchange spoof-wall hard veto
- Two-Stage 👀 GET READY pre-alert callback (`on_armed`) and ⏸️ SETUP CANCELLED formatting
- Exact zero-spread WIN / LOSS / TIE settlement against DeTrade 500ms Composite Index
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot import signal_views
from app.core.database import Base
from app.integrations.detrade_spread import BASELINE_SPREAD_OPTIONS, SpreadContractOption
from app.integrations.market_data.base import BookTicker, MarketTick
from app.integrations.market_data.composite_book import CompositeOrderBookService, compute_exp_weighted_obi
from app.models.entities import Signal, SignalDirection, SignalStatus, User, UserStatus
from app.services import signal_lifecycle, user_signals
from app.services.signal_intelligence import IntelligenceResult
from app.services.signal_lifecycle import SignalLifecycleService
from app.services.user_signals import UserSignalService
from app.signals.spread_engine import SpreadFeatures, evaluate_spread_signal


def test_composite_book_caps_notional_rejects_outliers_and_tracks_futures_lead():
    # Crossed book rejected
    assert compute_exp_weighted_obi([(101.0, 5.0)], [(100.0, 5.0)]) == (0.0, 0.0, 0.0)

    # $1M per-level notional cap prevents single whale order from hijacking OBI completely
    _, _, obi_huge = compute_exp_weighted_obi([(50000.0, 5000.0)], [(50001.0, 20.0)])  # $250M capped to $1M vs $1M
    assert abs(obi_huge) < 0.01

    svc = CompositeOrderBookService()
    t0 = 1000.0
    svc.record_spot_mid('BTC/USD', 50000.0, now_mono=t0)
    svc.record_venue_book('binance_fut', 'BTC/USD', [(50000.0, 4.0)], [(50001.0, 4.0)], now_mono=t0)

    # 3.1s later: futures rallies +10 bps while spot stays flat at 50000 -> positive futures lead
    t1 = t0 + 3.1
    svc.record_spot_mid('BTC/USD', 50000.0, now_mono=t1)
    svc.record_venue_book('binance_fut', 'BTC/USD', [(50050.0, 12.0)], [(50051.0, 2.0)], now_mono=t1)
    svc.record_venue_book('okx_swap', 'BTC/USD', [(50049.0, 10.0)], [(50050.0, 2.0)], now_mono=t1)
    # Crazy >10% outlier venue stripped automatically
    svc.record_venue_book('bybit_spot', 'BTC/USD', [(75000.0, 1.0)], [(75001.0, 99.0)], now_mono=t1)

    snap = svc.get_snapshot('BTC/USD', binance_spot_mid=50000.0, binance_spot_obi=0.55, now_mono=t1)
    assert 'bybit_spot' not in snap.fresh_venues
    assert snap.fresh_venue_count == 3
    assert snap.composite_obi > 0.55
    assert snap.venue_agreement == 1.0
    assert snap.futures_lead_bps > 8.0


def test_high_low_v1_selects_calm_btc_2m_skips_weak_1m_and_blocks_spoof_walls():
    btc_opts = list(BASELINE_SPREAD_OPTIONS['BTC/USD'])

    # 1. Macro 3m overextension + real seller absorption -> selects BTC 2m (+80%) with 10s calm window (never 1m +75%)
    macro_feat = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=52500.0,
        binance_mid=52500.0,
        binance_microprice=52500.0,
        detrade_price=52500.0,
        relative_lead_bps=-0.20,
        obi_l5=-0.28,
        tfi_5s=-0.20,
        tfi_2s=-0.25,
        delta_2s_bps=-0.40,
        delta_5s_bps=1.2,
        delta_15s_bps=2.0,
        delta_30s_bps=2.5,
        delta_180s_bps=24.0,
        fractal_efficiency=0.5,
        ema_trend='NEUTRAL',
        realized_15s_move=18.0,
        realized_30s_move=28.0,
        realized_60s_move=45.0,
        crowd_up_ratio=76.0,
        range_30s_bps=8.0,
        range_60s_bps=16.0,
        range_pos_60s=0.92,
        composite_obi=-0.32,
        fresh_venue_count=5,
        venue_agreement=0.80,
    )
    dec_2m = evaluate_spread_signal(macro_feat, options=btc_opts)
    assert dec_2m.direction == SignalDirection.DOWN
    assert dec_2m.regime_label == 'Macro 3m Reversal'
    assert dec_2m.selected_option is not None
    assert dec_2m.selected_option.delay_seconds == 120
    assert dec_2m.entry_window_seconds == 10

    # 2. Blind macro fade with OBI=0 (no order-book absorption) is rejected as NO_TRADE with armed pre-alert
    blind_macro = SpreadFeatures(
        **{**macro_feat.to_dict(), 'obi_l5': 0.0, 'composite_obi': 0.0, 'tfi_2s': 0.0, 'delta_2s_bps': 0.1}
    )
    dec_blind = evaluate_spread_signal(blind_macro, options=btc_opts)
    assert dec_blind.direction == SignalDirection.NO_TRADE
    assert dec_blind.armed_direction == 'DOWN'
    assert dec_blind.armed_delay_seconds == 120

    # 3. Single-exchange Binance spoof wall vetoed when multi-exchange composite disagrees
    spoof_launch = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=52500.0,
        binance_mid=52500.0,
        binance_microprice=52500.0,
        detrade_price=52500.0,
        relative_lead_bps=0.20,
        obi_l5=0.72,           # spoof wall on Binance Spot alone
        composite_obi=-0.22,   # other 4 exchanges lean bearish!
        fresh_venue_count=5,
        venue_agreement=0.80,
        tfi_5s=0.55,
        tfi_2s=0.35,
        delta_2s_bps=0.2,
        delta_5s_bps=0.4,
        delta_15s_bps=0.6,
        delta_30s_bps=0.9,
        fractal_efficiency=0.7,
        ema_trend='BULLISH',
        realized_15s_move=12.0,
        realized_30s_move=20.0,
        realized_60s_move=30.0,
        crowd_up_ratio=50.0,
        range_30s_bps=4.0,
        range_60s_bps=6.0,
    )
    assert evaluate_spread_signal(spoof_launch, options=btc_opts).direction == SignalDirection.NO_TRADE

    # 4. Low-payout trap (<75%) rejected as PAYOUT_TOO_LOW
    trap_opts = [SpreadContractOption('BTC/USD', 30, 0.0, 55.0, 55.0)]
    dec_trap = evaluate_spread_signal(macro_feat, options=trap_opts)
    assert dec_trap.direction == SignalDirection.NO_TRADE
    assert dec_trap.quality == 'PAYOUT_TOO_LOW'


@pytest.mark.asyncio
async def test_two_stage_armed_prealert_callback_and_cancelled_card(monkeypatch):
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    user = User(telegram_user_id=909, status=UserStatus.APPROVED, preferred_pair='BTC/USD')
    db.add(user)
    db.commit()
    db.refresh(user)

    monkeypatch.setattr(user_signals.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(user_signals.settings, 'signals_enabled', True)
    monkeypatch.setattr(user_signals.settings, 'signal_user_cooldown_seconds', 0.0)
    monkeypatch.setattr(user_signals.settings, 'signal_watch_poll_seconds', 0.30)

    def _armed_no_trade():
        dec = SimpleNamespace(
            confidence_pct=50,
            entry_window_seconds=8,
            armed_direction='DOWN',
            armed_reason='Price stretched +4.8 bps — waiting for seller depth absorption',
            armed_delay_seconds=30,
            armed_payout_pct=85.0,
            to_dict=lambda: {'direction': 'NO_TRADE', 'quality': 'HOLD / CHOP DETECTED'},
        )
        return IntelligenceResult(
            market='BTCUSDT',
            game_market='BTC/USD',
            direction=SignalDirection.NO_TRADE,
            quality='HOLD / CHOP DETECTED',
            reference_price=52500.0,
            market_snapshot=None,
            features=None,
            decision=dec,
            reason='Waiting for seller depth.',
            service_available=True,
            delay_seconds=30,
            spread_value=0.0,
            payout_pct=85.0,
            engine_details={'fresh_venue_count': 5, 'total_venue_count': 6},
        )

    async def fake_scan(_pair):
        return _armed_no_trade()

    monkeypatch.setattr(user_signals.signal_intelligence_service, 'scan', fake_scan)
    prealerts: list[str] = []

    async def on_armed(cand, rem_s):
        prealerts.append(signal_views.format_armed_prealert(cand, rem_s))

    try:
        res = await UserSignalService(db).request_scan(user.id, watch_seconds=0.45, on_armed=on_armed)
        assert res.available is True
        assert res.was_armed is True
        assert len(prealerts) == 1
        assert '👀 GET READY — BTC/USD (SETUP FORMING)' in prealerts[0]
        assert '🔴 DOWN (30s • +85%)' in prealerts[0]
        assert '5/6 exchange books live' in prealerts[0]
        cancelled_card = signal_views.format_signal(res.signal, was_armed=res.was_armed)
        assert '⏸️ SETUP CANCELLED — Did Not Confirm' in cancelled_card
    finally:
        db.close()


@pytest.mark.asyncio
async def test_zero_spread_lifecycle_settlement_handles_win_loss_and_tie(monkeypatch):
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    now = datetime(2026, 12, 4, 15, 0, 30, tzinfo=timezone.utc)
    expiry = now - timedelta(seconds=1)

    for close_p, expected in [(52500.01, SignalStatus.WIN), (52499.99, SignalStatus.LOSS), (52500.00, SignalStatus.TIE)]:
        with Session() as db:
            sig = Signal(
                market='BTC/USD',
                product='BC_HIGH_LOW',
                direction=SignalDirection.UP,
                status=SignalStatus.ACTIVE,
                strategy_version='HIGH_LOW_V1',
                delay_seconds=30,
                spread_value=0.0,
                payout_pct=85.0,
                reference_entry_price=52500.00,
                target_price=52500.00,
                entry_at=expiry - timedelta(seconds=30),
                expiry_at=expiry,
                features_snapshot={},
            )
            db.add(sig)
            db.commit()
            db.refresh(sig)

            tick = MarketTick('BTCUSDT', close_p, 1.0, expiry, 'DETRADE_INDEX', False)
            book = BookTicker('BTCUSDT', close_p, 10.0, close_p, 10.0, now, 'DETRADE_INDEX')
            snap = SimpleNamespace(book_ticker=book, recent_ticks=(tick,))
            monkeypatch.setattr(signal_lifecycle.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: snap)

            settled = await SignalLifecycleService(db).settle_if_due(sig, now=now)
            assert settled.status == expected
            assert settled.reference_expiry_price == pytest.approx(close_p)


def test_market_closed_and_payout_too_low_cards_format_cleanly():
    sig_closed = Signal(
        market='BTC/USD',
        product='BC_HIGH_LOW',
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        strategy_version='HIGH_LOW_V1',
        decision_reason='BTC/USD is temporarily closed on BC.GAME — reopens at 01:00 WAT (00:00 UTC, in 2h 40m).',
        features_snapshot={'_decision': {'quality': 'MARKET_CLOSED'}},
    )
    txt_c = signal_views.format_signal(sig_closed)
    assert '🔒 MARKET CLOSED ON BC.GAME' in txt_c
    assert '01:00 WAT' in txt_c

    sig_pay = Signal(
        market='BTC/USD',
        product='BC_HIGH_LOW',
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        strategy_version='HIGH_LOW_V1',
        decision_reason='BTC/USD High Low payout dropped to +55% (below our +75% minimum edge threshold).',
        features_snapshot={'_decision': {'quality': 'PAYOUT_TOO_LOW'}},
    )
    txt_p = signal_views.format_signal(sig_pay)
    assert '⚠️ NO TRADE — Payout Protection Active' in txt_p
    assert '+55%' in txt_p
