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
        obi_l5=-0.40,
        tfi_5s=-0.28,
        tfi_2s=-0.26,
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
        composite_obi=-0.42,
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
        assert '👀 GET READY — BTC/USD' in prealerts[0]
        assert '🔴 DOWN  •  30s (+85%)' in prealerts[0]
        assert 'spread' not in prealerts[0].lower()
        cancelled_card = signal_views.format_signal(res.signal, was_armed=res.was_armed)
        assert '⏸️ BTC/USD — NO NEW SIGNAL' in cancelled_card
        assert 'earlier signal is unaffected' in cancelled_card
        assert 'CANCELLED' not in cancelled_card
        assert 'spread' not in cancelled_card.lower()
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
    assert '🔒 BTC/USD — MARKET CLOSED' in txt_c
    assert '01:00 WAT' in txt_c
    assert 'spread' not in txt_c.lower()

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
    assert '⚠️ BTC/USD — NO TRADE (Low Payout)' in txt_p
    assert '+55%' in txt_p
    assert 'spread' not in txt_p.lower()


def test_okx_swap_ct_val_scaling_prevents_100x_cap_distortion():
    from app.integrations.market_data.composite_book import parse_okx_book_levels

    # 500 BTC-USDT-SWAP contracts = 5.0 BTC ($250k), NOT 500 BTC ($25M clamped to $1M!)
    bids_scaled = parse_okx_book_levels('BTC-USDT-SWAP', [['50000', '500']])
    asks_scaled = parse_okx_book_levels('BTC-USDT-SWAP', [['50001', '50']])
    assert bids_scaled == [(50000.0, 5.0)]
    assert asks_scaled == [(50001.0, 0.5)]
    _, _, obi_scaled = compute_exp_weighted_obi(bids_scaled, asks_scaled)
    assert obi_scaled > 0.75

    # Without ctVal scaling both sides would slam into $1M cap and flatten OBI to ~0
    _, _, obi_raw_bug = compute_exp_weighted_obi([(50000.0, 500.0)], [(50001.0, 50.0)])
    assert abs(obi_raw_bug) < 0.01

    # SOL-USDT-SWAP (ctVal=1.0) and spot BTC-USDT stay 1:1
    assert parse_okx_book_levels('SOL-USDT-SWAP', [['60', '200']]) == [(60.0, 200.0)]
    assert parse_okx_book_levels('BTC-USDT', [['50000', '2.5']]) == [(50000.0, 2.5)]


def test_bybit_local_book_snapshot_delta_delete_reset_and_cross():
    from app.integrations.market_data.composite_book import _BybitLocalBook

    lb = _BybitLocalBook()
    # Ignore delta arriving before initial snapshot
    b, a, reset = lb.apply('delta', {'u': 5, 'b': [['100', '1']], 'a': [['101', '1']]})
    assert b == [] and a == [] and not reset

    # Initial snapshot
    b, a, reset = lb.apply(
        'snapshot',
        {'u': 10, 'b': [['99', '2'], ['100', '3']], 'a': [['102', '4'], ['101', '5']]},
    )
    assert b == [(100.0, 3.0), (99.0, 2.0)]
    assert a == [(101.0, 5.0), (102.0, 4.0)]
    assert not reset

    # Delta: delete 100 bid, update 101 ask, insert 99.5 bid
    b, a, reset = lb.apply(
        'delta',
        {'u': 11, 'b': [['100', '0'], ['99.5', '7']], 'a': [['101', '9']]},
    )
    assert b == [(99.5, 7.0), (99.0, 2.0)]
    assert a == [(101.0, 9.0), (102.0, 4.0)]
    assert not reset

    # Server reset (u == 1) replaces old book completely
    b, a, reset = lb.apply('delta', {'u': 1, 'b': [['200', '1']], 'a': [['201', '2']]})
    assert b == [(200.0, 1.0)] and a == [(201.0, 2.0)] and not reset

    # 3 consecutive crossed delta updates trigger reconnect/resync flag
    for expected_reset in (False, False, True):
        _, _, reset = lb.apply('delta', {'u': 2, 'b': [['202', '1']], 'a': []})
        assert reset is expected_reset


def test_unified_spot_history_no_jitter_and_external_obi_spoof_veto():
    svc = CompositeOrderBookService()
    t0 = 2000.0
    # Feed static spot offset between Binance (50000) and OKX/Bybit (50010); reverse call order at t1!
    svc.record_venue_book('okx_spot', 'BTC/USD', [(50009.5, 2.0)], [(50010.5, 2.0)], now_mono=t0)
    svc.record_venue_book('bybit_spot', 'BTC/USD', [(50009.5, 2.0)], [(50010.5, 2.0)], now_mono=t0)
    svc.record_spot_mid('BTC/USD', 50000.0, now_mono=t0)  # median is STILL 50010, NOT overwritten to 50000!
    svc.record_venue_book('binance_fut', 'BTC/USD', [(50019.5, 2.0)], [(50020.5, 2.0)], now_mono=t0)

    t1 = t0 + 3.1
    svc.record_spot_mid('BTC/USD', 50000.0, now_mono=t1)
    svc.record_venue_book('okx_spot', 'BTC/USD', [(50009.5, 1.0)], [(50010.5, 2.0)], now_mono=t1)
    svc.record_venue_book('bybit_spot', 'BTC/USD', [(50009.5, 1.0)], [(50010.5, 2.0)], now_mono=t1)
    svc.record_venue_book('binance_fut', 'BTC/USD', [(50019.5, 1.0)], [(50020.5, 2.0)], now_mono=t1)
    svc.record_venue_book('okx_swap', 'BTC/USD', [(50019.5, 1.0)], [(50020.5, 2.0)], now_mono=t1)
    svc.record_venue_book('bybit_fut', 'BTC/USD', [(50019.5, 1.0)], [(50020.5, 2.0)], now_mono=t1)

    # Massive fake Binance Spot wall (+0.95) while ALL 5 other venues lean bearish (-0.333 each)
    snap = svc.get_snapshot('BTC/USD', binance_spot_mid=50000.0, binance_spot_obi=0.95, now_mono=t1)
    assert snap.futures_lead_bps == pytest.approx(0.0, abs=0.05)
    assert snap.includes_binance_spot is True
    assert snap.external_venue_count == 5
    assert snap.external_obi is not None and snap.external_obi < -0.30
    # Composite OBI pulled close to 0 by Binance's own wall (previously bypassed spoof check!)
    assert snap.composite_obi > -0.05

    spoof_feat = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=50000.0,
        binance_mid=50000.0,
        binance_microprice=50000.0,
        detrade_price=50000.0,
        relative_lead_bps=0.2,
        obi_l5=0.95,
        tfi_5s=0.60,
        tfi_2s=0.45,
        delta_2s_bps=0.1,
        delta_5s_bps=0.3,
        delta_15s_bps=0.4,
        delta_30s_bps=0.5,
        fractal_efficiency=0.7,
        ema_trend='BULLISH',
        realized_15s_move=12.0,
        realized_30s_move=20.0,
        realized_60s_move=30.0,
        crowd_up_ratio=50.0,
        range_30s_bps=4.0,
        range_60s_bps=6.0,
        composite_obi=snap.composite_obi,
        external_obi=snap.external_obi,
        external_venue_count=snap.external_venue_count,
        composite_includes_binance=True,
        fresh_venue_count=6,
        venue_agreement=snap.venue_agreement,
    )
    assert evaluate_spread_signal(spoof_feat, options=list(BASELINE_SPREAD_OPTIONS['BTC/USD'])).direction == SignalDirection.NO_TRADE


@pytest.mark.asyncio
async def test_settle_if_due_waits_for_detrade_before_deadline_even_with_binance_tick(monkeypatch):
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    expiry = datetime(2026, 12, 4, 15, 0, 30, tzinfo=timezone.utc)
    just_after = expiry + timedelta(milliseconds=200)
    past_deadline = expiry + timedelta(seconds=7)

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
            reference_entry_price=50000.0,
            target_price=50000.0,
            entry_at=expiry - timedelta(seconds=30),
            expiry_at=expiry,
            features_snapshot={},
        )
        db.add(sig)
        db.commit()
        db.refresh(sig)

        # DeTrade 500ms tick hasn't crossed expiry yet, while Binance already has a tick at expiry+100ms
        dt_old = SimpleNamespace(
            book_ticker=BookTicker('BTCUSDT', 50002.0, 10.0, 50002.0, 10.0, expiry - timedelta(milliseconds=100), 'DETRADE_INDEX'),
            recent_ticks=(),
        )
        async def fake_bn_snap(_sym, _age):
            return SimpleNamespace(fresh=True, price=50005.0, event_time=expiry + timedelta(milliseconds=100), provider='BINANCE_SPOT')

        monkeypatch.setattr(signal_lifecycle.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: dt_old)
        monkeypatch.setattr(signal_lifecycle.market_data_service.cache, 'get_snapshot', fake_bn_snap)

        # Must stay ACTIVE while inside the 5s settlement window!
        mid_sig = await SignalLifecycleService(db).settle_if_due(sig, now=just_after)
        assert mid_sig.status == SignalStatus.ACTIVE

        # Once DeTrade's next 500ms tick arrives inside the window -> settles WIN
        dt_close_tick = MarketTick('BTCUSDT', 50004.0, 1.0, expiry + timedelta(milliseconds=350), 'DETRADE_INDEX', False)
        dt_ready = SimpleNamespace(
            book_ticker=BookTicker('BTCUSDT', 50004.0, 10.0, 50004.0, 10.0, expiry + timedelta(milliseconds=350), 'DETRADE_INDEX'),
            recent_ticks=(dt_close_tick,),
        )
        monkeypatch.setattr(signal_lifecycle.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: dt_ready)
        done_sig = await SignalLifecycleService(db).settle_if_due(sig, now=expiry + timedelta(milliseconds=500))
        assert done_sig.status == SignalStatus.WIN

        # Separate signal past full deadline -> expires with clean High Low message (no 'Spread')
        sig2 = Signal(
            market='BTC/USD',
            product='BC_HIGH_LOW',
            direction=SignalDirection.UP,
            status=SignalStatus.ACTIVE,
            strategy_version='HIGH_LOW_V1',
            delay_seconds=30,
            spread_value=0.0,
            payout_pct=85.0,
            reference_entry_price=50000.0,
            target_price=50000.0,
            entry_at=expiry - timedelta(seconds=30),
            expiry_at=expiry,
            features_snapshot={},
        )
        db.add(sig2)
        db.commit()
        db.refresh(sig2)
        monkeypatch.setattr(signal_lifecycle.detrade_observer, 'get_index_snapshot', lambda *_a, **_k: dt_old)
        exp_sig = await SignalLifecycleService(db).settle_if_due(sig2, now=past_deadline)
        assert exp_sig.status == SignalStatus.EXPIRED
        assert 'High Low' in (exp_sig.status_reason or '')
        assert 'Spread' not in (exp_sig.status_reason or '')


def test_dead_flat_frozen_market_asymmetric_payout_and_confirmed_vs_strong():
    btc_opts = list(BASELINE_SPREAD_OPTIONS['BTC/USD'])

    # Freshly frozen live market (live_rng == 0.0) blocked even if stale historical move is large
    frozen = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=50000.0,
        binance_mid=50000.0,
        binance_microprice=50000.0,
        detrade_price=50000.0,
        relative_lead_bps=0.0,
        obi_l5=-0.40,
        tfi_5s=-0.30,
        tfi_2s=-0.30,
        delta_2s_bps=0.0,
        delta_5s_bps=0.0,
        delta_15s_bps=5.0,
        delta_30s_bps=6.0,
        fractal_efficiency=0.5,
        ema_trend='NEUTRAL',
        realized_15s_move=20.0,
        realized_30s_move=35.0,
        realized_60s_move=50.0,
        crowd_up_ratio=50.0,
        range_10s_bps=0.0,
        range_15s_bps=0.0,
        range_30s_bps=0.0,
        range_60s_bps=0.0,
        has_live_range_sample=True,
    )
    dec_frozen = evaluate_spread_signal(frozen, options=btc_opts)
    assert dec_frozen.direction == SignalDirection.NO_TRADE
    assert dec_frozen.quality == 'DEAD_FLAT'

    # Asymmetric payout: UP=+68% (<75%), DOWN=+85% -> bullish UP setup must report PAYOUT_TOO_LOW, not DEAD_FLAT
    bull_feat = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=50000.0,
        binance_mid=50000.0,
        binance_microprice=50000.0,
        detrade_price=50000.0,
        relative_lead_bps=0.0,
        obi_l5=0.45,
        tfi_5s=0.35,
        tfi_2s=0.30,
        delta_2s_bps=0.4,
        delta_5s_bps=-1.0,
        delta_15s_bps=-10.0,
        delta_30s_bps=-12.0,
        fractal_efficiency=0.5,
        ema_trend='NEUTRAL',
        realized_15s_move=15.0,
        realized_30s_move=25.0,
        realized_60s_move=40.0,
        crowd_up_ratio=45.0,
        range_30s_bps=12.0,
        range_60s_bps=14.0,
        has_live_range_sample=True,
    )
    asym_opts = [SpreadContractOption('BTC/USD', 30, 0.0, high_odds_pct=68.0, low_odds_pct=85.0)]
    dec_asym = evaluate_spread_signal(bull_feat, options=asym_opts)
    assert dec_asym.direction == SignalDirection.NO_TRADE
    assert dec_asym.quality == 'PAYOUT_TOO_LOW'

    # Baseline Mode 1B (|obi|=0.38, tfi2=-0.22, no blowoff bonuses) is CONFIRMED, not auto-inflated to STRONG
    base_macro = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=50000.0,
        binance_mid=50000.0,
        binance_microprice=50000.0,
        detrade_price=50000.0,
        relative_lead_bps=0.0,
        obi_l5=-0.38,
        tfi_5s=-0.10,
        tfi_2s=-0.22,
        delta_2s_bps=-0.10,
        delta_5s_bps=0.5,
        delta_15s_bps=1.0,
        delta_30s_bps=1.5,
        delta_180s_bps=20.0,
        fractal_efficiency=0.5,
        ema_trend='NEUTRAL',
        realized_15s_move=15.0,
        realized_30s_move=25.0,
        realized_60s_move=40.0,
        crowd_up_ratio=55.0,
        range_30s_bps=6.0,
        range_60s_bps=12.0,
        range_pos_60s=0.90,
        has_live_range_sample=True,
    )
    dec_base = evaluate_spread_signal(base_macro, options=btc_opts)
    assert dec_base.direction == SignalDirection.DOWN
    assert dec_base.quality == 'CONFIRMED'


def test_d180_bps_no_cross_venue_usdt_leak_when_binance_unavailable():
    from app.integrations.market_data.base import Candle
    from app.signals.spread_engine import build_spread_features

    now = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)
    dt_book = BookTicker('BTCUSDT', 50000.0, 10.0, 50000.0, 10.0, now, 'DETRADE_INDEX')
    candles = [
        Candle(
            symbol='BTCUSDT',
            interval='1m',
            open_time=now - timedelta(minutes=5 - i),
            close_time=now - timedelta(minutes=4 - i),
            open=50200.0,
            high=50210.0,
            low=50190.0,
            close=50200.0,
            volume=10.0,
            quote_volume=502000.0,
            trade_count=50,
            taker_buy_base_volume=5.0,
            taker_buy_quote_volume=251000.0,
            closed=True,
            provider='BINANCE_SPOT',
        )
        for i in range(5)
    ]
    feats = build_spread_features(
        'BTC/USD',
        detrade_book=dt_book,
        detrade_ticks=(),
        detrade_bars=(),
        binance_book=None,
        binance_depth=None,
        binance_ticks=(),
        binance_bars=(),
        binance_candles=candles,
        now=now,
    )
    assert feats.d180_bps == 0.0 if hasattr(feats, 'd180_bps') else feats.delta_180s_bps == 0.0


@pytest.mark.asyncio
async def test_ui_channel_gate_no_reply_keyboard_crash_pair_selector_and_hl_status(monkeypatch):
    from pathlib import Path
    from telegram import ReplyKeyboardMarkup
    from app.bot import handlers, spread_status_handler
    from app.integrations.detrade_spread import spread_odds_registry

    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        u = User(telegram_user_id=777, status=UserStatus.APPROVED, preferred_pair='BTC/USD')
        db.add(u)
        db.commit()
        db.refresh(u)

        sent: list[str] = []
        class FakeChat:
            async def send_message(self, text, **_kw):
                sent.append(text)
        await handlers._send_pair_selector(FakeChat(), db, u)
        assert sent and '_(' not in sent[0] and ')_' not in sent[0]

    # channel_gate_callback for APPROVED user must NOT pass ReplyKeyboardMarkup into edit_message_text
    monkeypatch.setattr(handlers, 'SessionLocal', Session)
    async def always_member(_b, _uid):
        return True
    monkeypatch.setattr(handlers, 'check_channel_membership', always_member)

    edit_calls: list[dict] = []
    bot_sends: list[dict] = []

    class FakeQuery:
        from_user = SimpleNamespace(id=777, username='trader', first_name='Test')
        message = None
        async def answer(self, *_a, **_kw):
            pass
        async def edit_message_text(self, text, reply_markup=None):
            assert not isinstance(reply_markup, ReplyKeyboardMarkup)
            edit_calls.append({'text': text, 'reply_markup': reply_markup})

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            bot_sends.append({'chat_id': chat_id, 'text': text, 'reply_markup': reply_markup})

    await handlers.channel_gate_callback(
        SimpleNamespace(callback_query=FakeQuery()),
        SimpleNamespace(bot=FakeBot()),
    )
    assert len(edit_calls) == 1
    assert len(bot_sends) == 1
    assert isinstance(bot_sends[0]['reply_markup'], ReplyKeyboardMarkup)

    # /hl_status layout check (clean HTML, blank line, no duplicated pair name, extreme-only 1m tag)
    monkeypatch.setattr(spread_status_handler.settings, 'owner_telegram_id', 777)
    future_ms = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp() * 1000)
    spread_odds_registry.update_symbol_status('BTC/USD', online=True, order_enabled=False, allow_trade_time_ms=future_ms)
    try:
        status_msgs: list[str] = []
        class OwnerChat:
            id = 777
            type = 'private'
            async def send_message(self, text, **_kw):
                status_msgs.append(text)
        await spread_status_handler.spread_status_command(
            SimpleNamespace(effective_user=SimpleNamespace(id=777), effective_chat=OwnerChat()),
            SimpleNamespace(),
        )
        assert status_msgs
        msg = status_msgs[0]
        assert '🛰️' in msg
        assert '1m: +75% (extreme only)' in msg
        assert 'Last odds (' in msg
        assert 'BTC/USD is temporarily closed' not in msg
        assert '\n\n🔹 <b>SOL/USD</b>' in msg
    finally:
        spread_odds_registry.update_symbol_status('BTC/USD', online=True, order_enabled=True, allow_trade_time_ms=None)

    # Zero stale High/Low Spread strings across pre-lander, funnel DMs, CAPI, render.yaml, .env.example
    root = Path(__file__).resolve().parent.parent
    for rel in (
        'static_lander/index.html',
        'app/services/lead_funnel_scheduler.py',
        'app/services/meta_capi.py',
        'render.yaml',
        '.env.example',
        'README.md',
    ):
        txt = (root / rel).read_text(encoding='utf-8')
        assert 'High/Low Spread' not in txt, f'Stale copy in {rel}'
        assert 'BC_HIGH_LOW_SPREAD' not in txt, f'Stale product in {rel}'
        assert 'SPREAD_BREAKOUT_V1' not in txt, f'Stale strategy in {rel}'
        assert 'XRP' not in txt and 'DOGE' not in txt, f'Stale alt pair in {rel}'


@pytest.mark.asyncio
async def test_detrade_duplicate_rest_tick_does_not_mask_frozen_feed():
    from app.integrations.detrade_observer import DeTradeObserver

    obs = DeTradeObserver()
    stale_ms = int((datetime.now(timezone.utc) - timedelta(seconds=12)).timestamp() * 1000)
    assert await obs._ingest_kline_tick({'s': 'BTC-USD', 'p': '50000', 't': stale_ms}, source='REST_BOOTSTRAP')
    orig_mono = obs.latest_ticks['BTC-USD']['received_monotonic'] - 8.0
    obs.latest_ticks['BTC-USD']['received_monotonic'] = orig_mono

    # Re-polling the exact same stale server timestamp must NOT refresh received_monotonic
    await obs._ingest_kline_tick({'s': 'BTC-USD', 'p': '50000', 't': stale_ms}, source='REST_BOOTSTRAP')
    assert obs.latest_ticks['BTC-USD']['received_monotonic'] == orig_mono
    assert obs.get_index_snapshot('BTC/USD', max_age_seconds=6.0) is None


def test_stuck_extreme_crowd_ratio_ignored_and_unaligned_2m_launch_blocked():
    from app.integrations.detrade_spread import SpreadOddsRegistry

    # 1. Sentiment staleness expires after 120s
    reg = SpreadOddsRegistry()
    reg.update_sentiment('BTC/USD', 62.0, now_mono=100.0)
    assert reg.get_up_ratio('BTC/USD', now_mono=150.0) == 62.0
    assert reg.get_up_ratio('BTC/USD', now_mono=225.0) is None

    # 2. Degenerate live 100.0% (BTC) / 0.0% (SOL) pool extremes must NOT penalize clean launches by -2
    btc_30s = [SpreadContractOption('BTC/USD', 30, 0.0, 85.0, 85.0)]
    up_launch = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=44500.0,
        binance_mid=44500.0,
        binance_microprice=44500.0,
        detrade_price=44500.0,
        relative_lead_bps=0.1,
        obi_l5=0.50,
        tfi_5s=0.45,
        tfi_2s=0.20,
        delta_2s_bps=0.2,
        delta_5s_bps=0.4,
        delta_15s_bps=0.6,
        delta_30s_bps=0.8,
        fractal_efficiency=0.7,
        ema_trend='BULLISH',
        realized_15s_move=15.0,
        realized_30s_move=25.0,
        realized_60s_move=40.0,
        crowd_up_ratio=100.0,  # single/empty-pool extreme seen live on DeTrade
        range_30s_bps=5.0,
        range_60s_bps=7.0,
        macro_1m_bias='BEARISH',
        has_live_range_sample=True,
    )
    dec_30 = evaluate_spread_signal(up_launch, options=btc_30s)
    assert dec_30.direction == SignalDirection.UP

    # Same for SOL 0.0% on a clean DOWN launch
    down_launch = SpreadFeatures(
        **{
            **up_launch.to_dict(),
            'game_market': 'SOL/USD',
            'binance_symbol': 'SOLUSDT',
            'entry_price': 57.0,
            'binance_mid': 57.0,
            'binance_microprice': 57.0,
            'detrade_price': 57.0,
            'obi_l5': -0.50,
            'tfi_5s': -0.45,
            'tfi_2s': -0.35,
            'delta_2s_bps': -0.2,
            'delta_5s_bps': -0.4,
            'delta_15s_bps': -0.6,
            'delta_30s_bps': -0.8,
            'ema_trend': 'BEARISH',
            'crowd_up_ratio': 0.0,
            'range_15s_bps': 4.0,
            'realized_15s_move': 0.05,
            'realized_30s_move': 0.08,
            'realized_60s_move': 0.12,
        }
    )
    sol_15s = [SpreadContractOption('SOL/USD', 15, 0.0, 85.0, 85.0)]
    assert evaluate_spread_signal(down_launch, options=sol_15s).direction == SignalDirection.DOWN

    # 3. Unaligned 5s Order-Book Launch must NOT fire on BTC 2m (+80%) when 30s drops <75%
    btc_2m_only = [
        SpreadContractOption('BTC/USD', 30, 0.0, 70.0, 70.0),
        SpreadContractOption('BTC/USD', 60, 0.0, 65.0, 65.0),
        SpreadContractOption('BTC/USD', 120, 0.0, 80.0, 80.0),
    ]
    dec_2m_counter = evaluate_spread_signal(up_launch, options=btc_2m_only)
    assert dec_2m_counter.direction == SignalDirection.NO_TRADE
    assert dec_2m_counter.quality == 'LOW_EDGE'

    # Aligned macro 1m trend + high conviction (score >= 6) DOES fire cleanly on BTC 2m (+80%)
    strong_aligned = SpreadFeatures(
        **{
            **up_launch.to_dict(),
            'obi_l5': 0.58,
            'tfi_2s': 0.38,
            'macro_1m_bias': 'BULLISH',
        }
    )
    dec_2m_ok = evaluate_spread_signal(strong_aligned, options=btc_2m_only)
    assert dec_2m_ok.direction == SignalDirection.UP
    assert dec_2m_ok.selected_option is not None
    assert dec_2m_ok.selected_option.delay_seconds == 120


def test_trend_awareness_never_fades_active_uptrend_and_volatility_pause():
    btc_opts = list(BASELINE_SPREAD_OPTIONS['BTC/USD'])
    sol_opts = [
        SpreadContractOption('SOL/USD', 15, 0.0, 85.0, 85.0),
        SpreadContractOption('SOL/USD', 30, 0.0, 80.0, 80.0),
    ]

    # 1. Active volatile uptrend (15 bps typ 30s move, +18 bps rally, still rising!)
    # Previously triggered Mode 1A/1B DOWN because stretch_30 was capped at 10 bps!
    active_uptrend_weak_ask = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=44000.0,
        binance_mid=44000.0,
        binance_microprice=44000.0,
        detrade_price=44000.0,
        relative_lead_bps=0.0,
        obi_l5=-0.30,
        composite_obi=-0.28,
        fresh_venue_count=6,
        venue_agreement=0.67,
        composite_includes_binance=True,
        tfi_5s=-0.10,
        tfi_2s=-0.10,
        delta_2s_bps=0.8,      # still rising!
        delta_5s_bps=3.5,
        delta_15s_bps=10.0,
        delta_30s_bps=18.0,
        delta_180s_bps=32.0,
        fractal_efficiency=0.68,
        ema_trend='BULLISH',
        macro_1m_bias='BULLISH',
        realized_15s_move=44.0,
        realized_30s_move=66.0,  # 15 bps typ_30_bps
        realized_60s_move=99.0,
        crowd_up_ratio=50.0,
        range_30s_bps=22.0,
        range_60s_bps=38.0,
        range_pos_30s=0.85,
        range_pos_60s=0.90,
        has_live_range_sample=True,
    )
    dec_no_down = evaluate_spread_signal(active_uptrend_weak_ask, options=btc_opts)
    assert dec_no_down.direction != SignalDirection.DOWN
    assert dec_no_down.armed_direction != 'DOWN'

    # Even with bearish Mode 2 OBI flicker during a strong uptrend -> blocked (no counter-trend DOWN!)
    counter_launch = SpreadFeatures(
        **{
            **active_uptrend_weak_ask.to_dict(),
            'obi_l5': -0.52,
            'composite_obi': -0.50,
            'tfi_5s': -0.42,
            'tfi_2s': -0.25,
            'delta_5s_bps': -0.2,
            'delta_15s_bps': -0.3,
            'delta_30s_bps': 1.0,
        }
    )
    assert evaluate_spread_signal(counter_launch, options=btc_opts).direction != SignalDirection.DOWN

    # 2. Same active uptrend WITH buyers reloading -> fires UP (Trend Continuation), even at 78% of 60s range!
    trend_cont = SpreadFeatures(
        **{
            **active_uptrend_weak_ask.to_dict(),
            'obi_l5': 0.52,
            'composite_obi': 0.50,
            'external_obi': 0.49,
            'external_venue_count': 5,
            'tfi_5s': 0.42,
            'tfi_2s': 0.28,
            'delta_2s_bps': 0.4,
            'delta_5s_bps': 2.0,
            'delta_15s_bps': 6.0,
            'delta_30s_bps': 11.0,
            'range_pos_30s': 0.72,
            'range_pos_60s': 0.78,
        }
    )
    dec_up = evaluate_spread_signal(trend_cont, options=btc_opts)
    assert dec_up.direction == SignalDirection.UP
    assert dec_up.regime_label == 'Trend Continuation'

    # 3. SOL reversal prefers 30s (+80%) and NEVER knife-catches on 15s (+85%)
    sol_rev = SpreadFeatures(
        game_market='SOL/USD',
        binance_symbol='SOLUSDT',
        entry_price=57.0,
        binance_mid=57.0,
        binance_microprice=57.0,
        detrade_price=57.0,
        relative_lead_bps=-0.2,
        obi_l5=-0.46,
        composite_obi=-0.44,
        external_obi=-0.43,
        external_venue_count=5,
        composite_includes_binance=True,
        fresh_venue_count=6,
        venue_agreement=0.83,
        tfi_5s=-0.30,
        tfi_2s=-0.32,
        delta_2s_bps=-0.6,
        delta_5s_bps=0.5,
        delta_15s_bps=9.0,
        delta_30s_bps=11.0,
        delta_180s_bps=6.0,
        fractal_efficiency=0.40,
        ema_trend='NEUTRAL',
        macro_1m_bias='NEUTRAL',
        realized_15s_move=0.015,
        realized_30s_move=0.025,  # ~4.4 bps typ -> stretch_30 ~ 8.3 bps
        realized_60s_move=0.04,
        crowd_up_ratio=50.0,
        range_15s_bps=9.0,
        range_30s_bps=12.0,
        range_60s_bps=14.0,
        has_live_range_sample=True,
    )
    dec_sol = evaluate_spread_signal(sol_rev, options=sol_opts)
    assert dec_sol.direction == SignalDirection.DOWN
    assert dec_sol.selected_option is not None
    assert dec_sol.selected_option.delay_seconds == 30

    # 4. Extreme flash-crash volatility pauses safely with EXTREME_VOL card (zero spread text)
    crash_feat = SpreadFeatures(
        **{
            **trend_cont.to_dict(),
            'realized_30s_move': 150.0,  # ~34 bps typ_30_bps >= 28 bps threshold
            'range_60s_bps': 110.0,
        }
    )
    dec_crash = evaluate_spread_signal(crash_feat, options=btc_opts)
    assert dec_crash.direction == SignalDirection.NO_TRADE
    assert dec_crash.quality == 'EXTREME_VOL'
    crash_sig = Signal(
        market='BTC/USD',
        product='BC_HIGH_LOW',
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        strategy_version='HIGH_LOW_V1',
        features_snapshot={'_decision': {'quality': 'EXTREME_VOL'}},
    )
    txt = signal_views.format_signal(crash_sig)
    assert 'Extreme volatility right now' in txt
    assert 'spread' not in txt.lower()


def test_replace_pair_odds_purges_ghost_and_removed_timers_and_re_enables():
    from app.integrations.detrade_spread import SpreadOddsRegistry, format_price

    reg = SpreadOddsRegistry()
    # Baseline for SOL/USD reflects live 30s & 1m (no ghost 15s) and 5-decimal formatting
    assert [o.delay_seconds for o in reg.get_options_for_pair('SOL/USD')] == [30, 60]
    assert reg.is_live_synced('SOL/USD') is False
    assert format_price(57.12345, 'SOL/USD') == '$57.12345'

    # Simulate an earlier live 15s contract existing in memory
    reg.update_odds_item(
        {'symbol': 'SOL/USD', 'type': 1, 'time': 15, 'highOdds': 85, 'lowOdds': 85, 'status': True},
        source='LIVE_REST',
    )
    assert [o.delay_seconds for o in reg.get_options_for_pair('SOL/USD')] == [15, 30, 60]

    # BC.GAME stops offering SOL 15s -> replace_pair_odds purges 15s cleanly (and ignores 5s & type=3)
    count = reg.replace_pair_odds(
        'SOL/USD',
        [
            {'symbol': 'SOL/USD', 'type': 1, 'time': 5, 'highOdds': 85, 'lowOdds': 85, 'status': True},
            {'symbol': 'SOL/USD', 'type': 3, 'time': 15, 'highOdds': 95, 'lowOdds': 95, 'status': True},
            {'symbol': 'SOL/USD', 'type': 1, 'time': 30, 'highOdds': 80, 'lowOdds': 80, 'status': True},
            {'symbol': 'SOL/USD', 'type': 1, 'time': 60, 'highOdds': 60, 'lowOdds': 60, 'status': True},
        ],
        source='LIVE_REST',
    )
    assert count == 2
    assert reg.is_live_synced('SOL/USD') is True
    assert [o.delay_seconds for o in reg.get_options_for_pair('SOL/USD')] == [30, 60]
    assert all(o.source == 'LIVE_REST' for o in reg.get_options_for_pair('SOL/USD'))
    snap = reg.snapshot_summary()
    assert snap['SOL/USD']['live_synced'] is True
    assert snap['SOL/USD']['live_synced_age_seconds'] is not None
    assert snap['BTC/USD']['live_synced'] is False

    # If BC.GAME brings SOL 15s back later, replace_pair_odds automatically restores it
    count_back = reg.replace_pair_odds(
        'SOL/USD',
        [
            {'symbol': 'SOL/USD', 'type': 1, 'time': 15, 'highOdds': 85, 'lowOdds': 85, 'status': True},
            {'symbol': 'SOL/USD', 'type': 1, 'time': 30, 'highOdds': 80, 'lowOdds': 80, 'status': True},
        ],
        source='LIVE_REST',
    )
    assert count_back == 2
    assert [o.delay_seconds for o in reg.get_options_for_pair('SOL/USD')] == [15, 30]

    # Empty authoritative payload clears all timers (no ghost baseline fallback -> MARKET_CLOSED safely)
    assert reg.replace_pair_odds('SOL/USD', [], source='LIVE_REST') == 0
    assert reg.get_options_for_pair('SOL/USD') == []


@pytest.mark.asyncio
async def test_refresh_spread_metadata_replaces_odds_and_preserves_on_auth_error(monkeypatch):
    import httpx
    from app.integrations import detrade_observer as obs_mod
    from app.integrations.detrade_spread import SpreadOddsRegistry

    fresh_reg = SpreadOddsRegistry()
    # Inject a stale 15s SOL timer that must be purged on valid code=0 REST response
    fresh_reg.update_odds_item(
        {'symbol': 'SOL/USD', 'type': 1, 'time': 15, 'highOdds': 85, 'lowOdds': 85, 'status': True},
        source='BASELINE',
    )
    monkeypatch.setattr(obs_mod, 'spread_odds_registry', fresh_reg)

    responses: dict[str, dict] = {
        'BTC/USD': {
            'code': 0,
            'data': [
                {'symbol': 'BTC/USD', 'type': 1, 'time': 30, 'highOdds': 70, 'lowOdds': 70, 'status': True},
                {'symbol': 'BTC/USD', 'type': 1, 'time': 60, 'highOdds': 65, 'lowOdds': 65, 'status': True},
                {'symbol': 'BTC/USD', 'type': 1, 'time': 120, 'highOdds': 80, 'lowOdds': 80, 'status': True},
            ],
        },
        'SOL/USD': {
            'code': 0,
            'data': [
                {'symbol': 'SOL/USD', 'type': 1, 'time': 30, 'highOdds': 80, 'lowOdds': 80, 'status': True},
                {'symbol': 'SOL/USD', 'type': 1, 'time': 60, 'highOdds': 60, 'lowOdds': 60, 'status': True},
            ],
        },
    }

    class FakeResp:
        def __init__(self, payload: dict, status_code: int = 200):
            self._payload = payload
            self.status_code = status_code

        def json(self) -> dict:
            return self._payload

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, url: str, params: dict | None = None, headers: dict | None = None):
            if 'symbol/list' in url:
                return FakeResp({'code': 0, 'data': []})
            sym = (params or {}).get('symbol', '')
            return FakeResp(responses[sym])

    monkeypatch.setattr(httpx, 'AsyncClient', FakeClient)
    obs = obs_mod.DeTradeObserver()
    updated = await obs.refresh_spread_metadata(token='dummy-token')
    assert updated == 5
    assert [o.delay_seconds for o in fresh_reg.get_options_for_pair('SOL/USD')] == [30, 60]
    assert [o.delay_seconds for o in fresh_reg.get_options_for_pair('BTC/USD')] == [30, 60, 120]

    # Auth error payload (HTTP 200, code=603, data=None) must NOT wipe synced live contracts
    responses['SOL/USD'] = {'code': 603, 'msg': 'token expired', 'data': None}
    responses['BTC/USD'] = {'code': 603, 'msg': 'token expired', 'data': None}
    assert await obs.refresh_spread_metadata(token='expired-token') == 0
    assert [o.delay_seconds for o in fresh_reg.get_options_for_pair('SOL/USD')] == [30, 60]
    assert [o.delay_seconds for o in fresh_reg.get_options_for_pair('BTC/USD')] == [30, 60, 120]


@pytest.mark.asyncio
async def test_run_signal_scan_prevents_overlapping_double_tap_without_lockout(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app.bot import handlers

    started = asyncio.Event()
    release = asyncio.Event()
    call_count = 0
    should_raise = False

    class FakeSignalSvc:
        def __init__(self, _db):
            pass

        def get_user_pair(self, _user):
            return 'BTC/USD'

        async def request_scan(self, user_id, *, watch_seconds=0.0, on_armed=None):
            nonlocal call_count
            call_count += 1
            started.set()
            await release.wait()
            if should_raise:
                raise RuntimeError('transient scan error')
            return SimpleNamespace(available=False, signal=None, reason='done', was_armed=False)

    class FakeChat:
        def __init__(self):
            self.sent: list[str] = []

        async def send_message(self, text, **_kw):
            self.sent.append(text)
            return SimpleNamespace(delete=AsyncMock())

    monkeypatch.setattr(handlers, 'UserSignalService', FakeSignalSvc)
    monkeypatch.setattr(handlers.settings, 'signal_watch_max_seconds', 0.0)
    handlers._ACTIVE_USER_SCANS.clear()

    user = SimpleNamespace(id=99123)
    chat = FakeChat()
    t1 = asyncio.create_task(handlers._run_signal_scan(chat, None, user))
    await started.wait()

    # Concurrent double-tap while first scan is still active is ignored immediately
    ran_second = await handlers._run_signal_scan(chat, None, user)
    assert ran_second is False
    assert call_count == 1

    release.set()
    assert await t1 is True
    assert 99123 not in handlers._ACTIVE_USER_SCANS

    # Immediate back-to-back scan after completion succeeds (zero cooldown / zero lockout)
    ran_third = await handlers._run_signal_scan(chat, None, user)
    assert ran_third is True
    assert call_count == 2

    # Exception still releases lock cleanly via finally
    should_raise = True
    with pytest.raises(RuntimeError, match='transient scan error'):
        await handlers._run_signal_scan(chat, None, user)
    assert 99123 not in handlers._ACTIVE_USER_SCANS
