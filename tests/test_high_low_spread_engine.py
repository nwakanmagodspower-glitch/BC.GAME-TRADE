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
    reg.update_odds_item({'symbol': 'SOL-USD', 'type': 1, 'delaySeconds': 5, 'spread': '0', 'highOdds': 85, 'lowOdds': 85, 'status': 1})
    reg.update_odds_item({'symbol': 'SOL-USD', 'type': 1, 'delaySeconds': 15, 'spread': '0', 'highOdds': 86, 'lowOdds': 86, 'status': 1})
    reg.update_odds_item({'symbol': 'SOL-USD', 'type': 1, 'delaySeconds': 30, 'spread': '0', 'highOdds': 82, 'lowOdds': 82, 'status': 1})
    # Unsupported low-payout altcoin XRP/USD is ignored
    assert reg.update_odds_item({'symbol': 'XRP-USD', 'type': 1, 'delaySeconds': 30, 'highOdds': 50, 'lowOdds': 50, 'status': 1}) is False

    opts = reg.get_options_for_pair('SOL/USD')
    delays = [o.delay_seconds for o in opts]
    assert 5 not in delays
    assert delays == [15, 30, 60]
    assert opts[0].spread == 0.0
    assert opts[0].high_odds_pct == pytest.approx(86.0)
    assert opts[1].high_odds_pct == pytest.approx(82.0)

    # Market suspension sets pair closed
    reg.update_symbol_status({'symbol': 'SOL-USD', 'status': 0})
    assert reg.get_options_for_pair('SOL/USD') == []


def test_evaluate_spread_signal_detects_binance_lead_breakout_up_and_selects_optimal_timer():
    features = SpreadFeatures(
        game_market='SOL/USD',
        binance_symbol='SOLUSDT',
        entry_price=68.5000,
        binance_mid=68.5120,
        binance_microprice=68.5140,
        detrade_price=68.5000,
        relative_lead_bps=1.15,
        obi_l5=0.48,
        tfi_5s=0.45,
        tfi_2s=0.35,
        delta_2s_bps=0.40,
        delta_5s_bps=1.10,
        delta_15s_bps=1.80,
        delta_30s_bps=2.10,
        fractal_efficiency=0.68,
        ema_trend='BULLISH',
        realized_15s_move=0.025,
        realized_30s_move=0.045,
        realized_60s_move=0.065,
        crowd_up_ratio=0.54,
        range_15s_bps=3.2,
        range_30s_bps=4.8,
        range_60s_bps=6.5,
    )
    decision = evaluate_spread_signal(features)
    assert decision.direction == SignalDirection.UP
    assert decision.quality == 'STRONG'
    assert decision.selected_option is not None
    assert decision.selected_option.delay_seconds in {15, 30}
    assert decision.selected_option.spread == 0.0
    assert decision.target_price == pytest.approx(68.5000)
    # Honest calibrated win probability range (never inflated 92%-96%)
    assert 56 <= decision.confidence_pct <= 78


def test_evaluate_spread_signal_catches_overextended_spike_exhaustion_reversal_down():
    features = SpreadFeatures(
        game_market='SOL/USD',
        binance_symbol='SOLUSDT',
        entry_price=185.00,
        binance_mid=184.95,
        binance_microprice=184.94,
        detrade_price=185.00,
        relative_lead_bps=-0.95,  # +3 bear
        obi_l5=-0.40,             # strong seller depth absorption
        tfi_5s=-0.35,             # aggressive selling
        tfi_2s=-0.30,             # active 2s reversal flow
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

    # 1-tap 'pair:scan:XRP/USD' locks pair to XRP/USD and launches live scan immediately
    scanned = []

    async def fake_run_scan(chat, db, user, *, switched_pair=None):
        scanned.append((user.telegram_user_id, switched_pair))

    monkeypatch.setattr(handlers, '_run_signal_scan', fake_run_scan)
    scan_query = SimpleNamespace(
        from_user=SimpleNamespace(id=321, username='trader', first_name='Trader'),
        data='pair:scan:BTC/USD',
        message=SimpleNamespace(chat=SimpleNamespace()),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await handlers.pair_select_callback(SimpleNamespace(callback_query=scan_query), SimpleNamespace())
    with Session() as db:
        saved = db.query(User).filter_by(telegram_user_id=321).one()
        assert saved.preferred_pair == 'BTC/USD'
    assert scanned == [(321, 'BTC/USD')]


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
    assert 'BC.GAME CLASSIC HIGH LOW' in sent[0]
    assert 'Order Books (' in sent[0]
    assert 'BTC/USD' in sent[0]
    assert 'SOL/USD' in sent[0]


def test_wick_rejection_and_absorbed_flow_prevent_buying_failed_spike():
    # Bullish 15s move, but 2s flow flipped bearish (-0.40) and price rejected to bottom 20% of 10s range
    features = SpreadFeatures(
        game_market='XRP/USD',
        binance_symbol='XRPUSDT',
        entry_price=0.9600,
        binance_mid=0.9600,
        binance_microprice=0.9600,
        detrade_price=0.9600,
        relative_lead_bps=0.10,
        obi_l5=0.12,               # +1 bull
        tfi_5s=0.30,               # cancelled because tfi_2s <= -0.20!
        delta_2s_bps=-0.60,
        delta_5s_bps=0.50,         # +1 bull
        delta_15s_bps=0.80,        # +1 bull
        delta_30s_bps=0.40,
        fractal_efficiency=0.35,
        ema_trend='BULLISH',       # +1 bull -> 4 bull before wick rejection (-2) => 2 bull => NO_TRADE!
        realized_15s_move=0.00020,
        realized_30s_move=0.00035,
        realized_60s_move=0.00050,
        crowd_up_ratio=0.55,
        tfi_2s=-0.40,
        range_pos_10s=0.18,
        range_10s_bps=2.50,
    )
    decision = evaluate_spread_signal(features)
    assert decision.direction == SignalDirection.NO_TRADE


@pytest.mark.asyncio
async def test_legacy_reply_keyboard_buttons_auto_upgrade_user_menu(monkeypatch):
    from telegram.error import BadRequest

    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(handlers, 'SessionLocal', Session)
    monkeypatch.setattr(handlers.settings, 'telegram_channel_id', None)

    with Session() as db:
        db.add(User(telegram_user_id=707, status=UserStatus.APPROVED, first_name='VIPUser'))
        db.commit()

    sent_msgs: list[tuple[str, object]] = []

    class DummyChat:
        async def send_message(self, text: str, reply_markup=None):
            sent_msgs.append((text, reply_markup))

    scan_called = []

    async def fake_scan(chat, db, user):
        scan_called.append(user.telegram_user_id)

    monkeypatch.setattr(handlers, '_run_signal_scan', fake_scan)

    # 1. Existing user taps cached '⚡ BTC 5s Signal' -> menu upgraded + scan runs!
    upd_sig = SimpleNamespace(
        effective_user=SimpleNamespace(id=707, username='vip', first_name='VIPUser'),
        effective_chat=DummyChat(),
        message=SimpleNamespace(text='⚡ BTC 5s Signal', reply_text=AsyncMock()),
    )
    await handlers.text_input(upd_sig, SimpleNamespace(bot=None))
    assert len(sent_msgs) == 1
    assert 'Menu upgraded to Classic High Low' in sent_msgs[0][0]
    assert scan_called == [707]

    # 2. Existing user taps cached '📊 Win Stats' -> menu upgraded cleanly
    upd_stats = SimpleNamespace(
        effective_user=SimpleNamespace(id=707, username='vip', first_name='VIPUser'),
        effective_chat=DummyChat(),
        message=SimpleNamespace(text='📊 Win Stats', reply_text=AsyncMock()),
    )
    await handlers.text_input(upd_stats, SimpleNamespace(bot=None))
    assert len(sent_msgs) == 2
    assert 'upgraded to Classic High Low' in sent_msgs[1][0]

    # 2b. Existing user taps cached '⚡ Scan Spread Signal' -> seamlessly upgraded + scanned!
    upd_old_spread = SimpleNamespace(
        effective_user=SimpleNamespace(id=707, username='vip', first_name='VIPUser'),
        effective_chat=DummyChat(),
        message=SimpleNamespace(text='⚡ Scan Spread Signal', reply_text=AsyncMock()),
    )
    await handlers.text_input(upd_old_spread, SimpleNamespace(bot=None))
    assert len(sent_msgs) == 3
    assert 'Menu upgraded to Classic High Low' in sent_msgs[2][0]
    assert scan_called == [707, 707]

    # 3. Duplicate tap on already-selected pair ignores Telegram 'Message is not modified'
    async def raise_not_modified(*_a, **_kw):
        raise BadRequest('Message is not modified: specified new message content and reply markup are exactly the same')

    query = SimpleNamespace(
        from_user=SimpleNamespace(id=707, username='vip', first_name='VIPUser'),
        data='pair:select:BTC/USD',
        answer=AsyncMock(),
        edit_message_text=raise_not_modified,
    )
    await handlers.pair_select_callback(SimpleNamespace(callback_query=query), SimpleNamespace(bot=None))
    query.answer.assert_called_once()


def test_ev_loop_never_drops_valid_30s_option_when_15s_fails_spread_clearance():
    from app.integrations.detrade_spread import SpreadContractOption

    # 15s fails spread clearance (1.10 < 1.15) with higher payout/horizon_mult; 30s clears cleanly (1.60 >= 1.15)
    opts = [
        SpreadContractOption('XRP/USD', 15, 0.00010, 140.0, 140.0),
        SpreadContractOption('XRP/USD', 30, 0.00010, 110.0, 110.0),
    ]
    feats = SpreadFeatures(
        game_market='XRP/USD',
        binance_symbol='XRPUSDT',
        entry_price=0.95,
        binance_mid=0.95,
        binance_microprice=0.95,
        detrade_price=0.95,
        relative_lead_bps=1.2,
        obi_l5=0.35,
        tfi_5s=0.45,
        delta_2s_bps=0.8,
        delta_5s_bps=1.6,
        delta_15s_bps=2.5,
        delta_30s_bps=3.0,
        fractal_efficiency=0.70,
        ema_trend='BULLISH',
        realized_15s_move=0.00011,  # 1.10x -> rejected
        realized_30s_move=0.00016,  # 1.60x -> valid!
        realized_60s_move=0.00020,
        crowd_up_ratio=0.55,
        tfi_2s=0.45,
    )
    dec = evaluate_spread_signal(feats, options=opts)
    assert dec.direction == SignalDirection.UP
    assert dec.selected_option is not None
    assert dec.selected_option.delay_seconds == 30


def test_single_venue_returns_and_telescoping_lead_lag_have_zero_phantom_bias():
    from datetime import timedelta
    from app.integrations.market_data.base import BookTicker, MarketTick
    from app.integrations.market_data.five_second_bar import FiveSecondBarAggregator
    from app.signals.spread_engine import build_spread_features

    now = datetime.now(timezone.utc)
    # 1. Completely flat market with constant +3 bps Binance USDT vs DeTrade USD basis
    bn_p = 60018.0
    dt_p = 60000.0
    bn_agg = FiveSecondBarAggregator()
    dt_agg = FiveSecondBarAggregator()
    bn_ticks = []
    dt_ticks = []
    for sec in range(60, 0, -1):
        t = now - timedelta(seconds=sec)
        bn_agg.add_trade(bn_p, 1.0, False, t.timestamp())
        dt_agg.add_synthetic_tick(dt_p, int(t.timestamp() * 1000))
        dt_ticks.append(MarketTick('BTCUSDT', dt_p, 1.0, t, 'DETRADE_INDEX', None))
        if sec <= 15:
            bn_ticks.append(MarketTick('BTCUSDT', bn_p, 1.0, t, 'BINANCE_SPOT', False))

    flat_feats = build_spread_features(
        'BTC/USD',
        detrade_book=BookTicker('BTC-USD', dt_p, 10.0, dt_p, 10.0, now, 'DETRADE_INDEX'),
        detrade_ticks=dt_ticks,
        detrade_bars=dt_agg.get_bars_with_forming(),
        binance_book=BookTicker('BTCUSDT', bn_p, 10.0, bn_p, 10.0, now, 'BINANCE_SPOT'),
        binance_depth=None,
        binance_ticks=bn_ticks,
        binance_bars=bn_agg.get_bars_with_forming(),
        now=now,
    )
    assert flat_feats.delta_15s_bps == 0.0
    assert flat_feats.delta_30s_bps == 0.0
    assert flat_feats.relative_lead_bps == 0.0

    # 2. Synchronized +3 bps jump followed by 1.5s older DeTrade tick must yield 0.0 bps lead (not -2.0 bps!)
    dt_ts = now - timedelta(seconds=1.5)
    bn_sync_ticks = [
        MarketTick('BTCUSDT', 60000.0, 1.0, now - timedelta(seconds=5.0), 'BINANCE_SPOT', False),
        MarketTick('BTCUSDT', 60012.0, 1.0, now - timedelta(seconds=3.0), 'BINANCE_SPOT', False),
        MarketTick('BTCUSDT', 60018.0, 1.0, dt_ts, 'BINANCE_SPOT', False),
        MarketTick('BTCUSDT', 60018.0, 1.0, now, 'BINANCE_SPOT', False),
    ]
    dt_sync_ticks = [
        MarketTick('BTCUSDT', 60000.0, 1.0, now - timedelta(seconds=5.0), 'DETRADE_INDEX', None),
        MarketTick('BTCUSDT', 60000.0, 1.0, now - timedelta(seconds=4.5), 'DETRADE_INDEX', None),
        MarketTick('BTCUSDT', 60018.0, 1.0, dt_ts, 'DETRADE_INDEX', None),
    ]
    sync_feats = build_spread_features(
        'BTC/USD',
        detrade_book=BookTicker('BTC-USD', 60018.0, 10.0, 60018.0, 10.0, dt_ts, 'DETRADE_INDEX'),
        detrade_ticks=dt_sync_ticks,
        detrade_bars=[],
        binance_book=BookTicker('BTCUSDT', 60018.0, 10.0, 60018.0, 10.0, now, 'BINANCE_SPOT'),
        binance_depth=None,
        binance_ticks=bn_sync_ticks,
        binance_bars=[],
        now=now,
    )
    assert sync_feats.relative_lead_bps == 0.0


def test_book_history_eliminates_doge_bid_ask_bounce_noise():
    from datetime import timedelta
    from app.integrations.market_data.base import BookTicker, MarketTick
    from app.signals.spread_engine import build_spread_features

    now = datetime.now(timezone.utc)
    # Book is completely stationary at bid=0.05879, ask=0.05880 (1.7 bps spread), while trades bounce bid/ask
    books = [
        BookTicker('DOGEUSDT', 0.05879, 50000.0, 0.05880, 50000.0, now - timedelta(seconds=s), 'BINANCE_SPOT')
        for s in (10, 5, 2, 0)
    ]
    bouncing_ticks = [
        MarketTick('DOGEUSDT', 0.05879, 1000.0, now - timedelta(seconds=2), 'BINANCE_SPOT', True),
        MarketTick('DOGEUSDT', 0.05880, 1000.0, now - timedelta(seconds=1), 'BINANCE_SPOT', False),
        MarketTick('DOGEUSDT', 0.05879, 1000.0, now, 'BINANCE_SPOT', True),
    ]
    feats = build_spread_features(
        'DOGE/USD',
        detrade_book=BookTicker('DOGE-USD', 0.058795, 10.0, 0.058795, 10.0, now, 'DETRADE_INDEX'),
        detrade_ticks=[],
        detrade_bars=[],
        binance_book=books[-1],
        binance_depth=None,
        binance_ticks=bouncing_ticks,
        binance_bars=[],
        binance_books=books,
        now=now,
    )
    assert feats.delta_2s_bps == 0.0
    assert feats.delta_5s_bps == 0.0
    assert feats.range_10s_bps == 0.0


def test_anti_chase_blocks_buying_already_overextended_30s_pump_and_fades_on_obi_flip():
    # 1. Overextended +5.0 bps 30s pump with bullish OBI -> Anti-Chase blocks buying the top!
    chasing = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=60000.0,
        binance_mid=60000.0,
        binance_microprice=60000.0,
        detrade_price=60000.0,
        relative_lead_bps=0.20,
        obi_l5=0.25,
        tfi_5s=0.30,
        delta_2s_bps=0.20,
        delta_5s_bps=1.0,
        delta_15s_bps=3.8,
        delta_30s_bps=5.5,       # already way overextended!
        fractal_efficiency=0.60,
        ema_trend='BULLISH',
        realized_15s_move=14.0,
        realized_30s_move=22.0,
        realized_60s_move=30.0,
        crowd_up_ratio=0.60,
        tfi_2s=0.25,
        range_30s_bps=5.5,
    )
    dec_chase = evaluate_spread_signal(chasing)
    assert dec_chase.direction == SignalDirection.NO_TRADE

    # 2. Same overextended blow-off pump, NOW OBI & taker flow flip strongly negative -> Exhaustion Reversal DOWN!
    fading = SpreadFeatures(
        **{
            **chasing.to_dict(),
            'delta_30s_bps': 12.0,
            'delta_15s_bps': 10.0,
            'obi_l5': -0.46,
            'tfi_5s': -0.30,
            'tfi_2s': -0.35,
            'delta_2s_bps': -0.65,
        }
    )
    dec_fade = evaluate_spread_signal(fading)
    assert dec_fade.direction == SignalDirection.DOWN
    assert dec_fade.regime_label == 'Exhaustion Reversal'
    assert dec_fade.selected_option is not None
    assert dec_fade.selected_option.delay_seconds == 30
    assert dec_fade.entry_window_seconds == 8


def test_falling_knife_blocked_and_dynamic_entry_window_scales_by_timer_and_regime():
    from app.integrations.detrade_spread import SpreadContractOption

    # 1. Tight-spread 15s altcoin launch -> selects 15s with 2s dynamic entry window
    tight_opts = [
        SpreadContractOption('XRP/USD', 15, 0.00004, 110.0, 110.0),
        SpreadContractOption('XRP/USD', 30, 0.00008, 115.0, 115.0),
    ]
    launch_15 = SpreadFeatures(
        game_market='XRP/USD',
        binance_symbol='XRPUSDT',
        entry_price=1.0000,
        binance_mid=1.0000,
        binance_microprice=1.0000,
        detrade_price=1.0000,
        relative_lead_bps=0.25,
        obi_l5=0.55,
        tfi_5s=0.48,
        tfi_2s=0.35,
        delta_2s_bps=0.20,
        delta_5s_bps=0.40,
        delta_15s_bps=0.60,
        delta_30s_bps=0.80,
        delta_180s_bps=0.50,
        fractal_efficiency=0.65,
        ema_trend='BULLISH',
        realized_15s_move=0.00012,  # 3.0x 15s spread
        realized_30s_move=0.00016,  # 2.0x 30s spread
        realized_60s_move=0.00024,
        crowd_up_ratio=0.50,
        range_15s_bps=1.80,
        range_30s_bps=2.50,
    )
    dec_15 = evaluate_spread_signal(launch_15, options=tight_opts)
    assert dec_15.direction == SignalDirection.UP
    assert dec_15.selected_option is not None
    assert dec_15.selected_option.delay_seconds == 15
    assert dec_15.entry_window_seconds == 2

    # 2. Same setup on 30s BTC launch -> selects 30s with 4s dynamic entry window
    btc_opts = [
        SpreadContractOption('BTC/USD', 30, 5.5, 115.0, 115.0),
        SpreadContractOption('BTC/USD', 60, 7.2, 100.0, 100.0),
    ]
    launch_30 = SpreadFeatures(
        **{
            **launch_15.to_dict(),
            'game_market': 'BTC/USD',
            'binance_symbol': 'BTCUSDT',
            'entry_price': 60000.0,
            'binance_mid': 60000.0,
            'binance_microprice': 60000.0,
            'detrade_price': 60000.0,
            'realized_15s_move': 8.0,
            'realized_30s_move': 12.0,
            'realized_60s_move': 16.0,
            'range_30s_bps': 3.5,
        }
    )
    dec_30 = evaluate_spread_signal(launch_30, options=btc_opts)
    assert dec_30.direction == SignalDirection.UP
    assert dec_30.selected_option is not None
    assert dec_30.selected_option.delay_seconds == 30
    assert dec_30.entry_window_seconds == 4

    # 3. Falling-knife protection: trying to buy UP while 15s & 5s are actively dumping -> NO_TRADE
    falling_knife = SpreadFeatures(
        **{**launch_30.to_dict(), 'delta_5s_bps': -0.80, 'delta_15s_bps': -1.40, 'relative_lead_bps': 0.0}
    )
    dec_knife = evaluate_spread_signal(falling_knife, options=btc_opts)
    assert dec_knife.direction == SignalDirection.NO_TRADE

    # 4. High-volatility live session (BTC $54,100, 30s spread=11.0 / 2.03 bps, 60s swing=20 bps):
    # Chasing a +4.5 bps 5s / +10 bps 15s spike at the top of range MUST be blocked (NO_TRADE),
    # while fading a 60s range top (pos60=0.93) in a downtrend fires Range-Top Reversal DOWN (5s window),
    # and launching early from a low range position (pos30=0.35, pos60=0.40, d5=+0.9) fires UP cleanly!
    vol_opts = [
        SpreadContractOption('BTC/USD', 30, 11.0, 115.0, 115.0),
        SpreadContractOption('BTC/USD', 60, 15.0, 100.0, 100.0),
    ]
    vol_chase_top = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=54100.0,
        binance_mid=54100.0,
        binance_microprice=54100.0,
        detrade_price=54100.0,
        relative_lead_bps=0.35,
        obi_l5=0.52,
        tfi_5s=0.45,
        tfi_2s=0.35,
        delta_2s_bps=2.0,
        delta_5s_bps=4.5,
        delta_15s_bps=10.0,
        delta_30s_bps=12.0,
        delta_180s_bps=-5.0,
        fractal_efficiency=0.65,
        ema_trend='BULLISH',
        realized_15s_move=45.0,
        realized_30s_move=85.0,
        realized_60s_move=110.0,
        crowd_up_ratio=0.52,
        range_15s_bps=14.0,
        range_30s_bps=18.0,
        range_60s_bps=22.0,
        range_pos_30s=0.78,
        range_pos_60s=0.75,
    )
    assert evaluate_spread_signal(vol_chase_top, options=vol_opts).direction == SignalDirection.NO_TRADE

    vol_range_top_fade = SpreadFeatures(
        **{**vol_chase_top.to_dict(), 'obi_l5': -0.10, 'tfi_2s': -0.20, 'delta_2s_bps': -0.4, 'range_pos_60s': 0.93}
    )
    dec_fade_top = evaluate_spread_signal(vol_range_top_fade, options=vol_opts)
    assert dec_fade_top.direction == SignalDirection.DOWN
    assert dec_fade_top.regime_label == 'Range-Top Reversal'
    assert dec_fade_top.selected_option is not None
    assert dec_fade_top.selected_option.delay_seconds == 30
    assert dec_fade_top.entry_window_seconds == 5

    # Slow grind at 60s range top (delta_5s_bps = +0.6 < 3.0) must NOT blindly fade!
    vol_slow_grind = SpreadFeatures(
        **{**vol_range_top_fade.to_dict(), 'delta_5s_bps': 0.6, 'delta_15s_bps': 2.0, 'delta_30s_bps': 3.0}
    )
    assert evaluate_spread_signal(vol_slow_grind, options=vol_opts).direction == SignalDirection.NO_TRADE

    vol_clean_low_launch = SpreadFeatures(
        **{
            **vol_chase_top.to_dict(),
            'delta_2s_bps': 0.4, 'delta_5s_bps': 0.9, 'delta_15s_bps': 1.2, 'delta_30s_bps': 1.5,
            'range_pos_30s': 0.35, 'range_pos_60s': 0.40,
        }
    )
    dec_vol = evaluate_spread_signal(vol_clean_low_launch, options=vol_opts)
    assert dec_vol.direction == SignalDirection.UP
    assert dec_vol.selected_option is not None
    assert dec_vol.selected_option.delay_seconds == 30

    # B-Book extreme crowd-skew defense: marginal UP launch into an 88% UP crowd is penalized
    crowded_launch = SpreadFeatures(
        **{**vol_clean_low_launch.to_dict(), 'obi_l5': 0.46, 'tfi_5s': 0.36, 'tfi_2s': 0.10, 'relative_lead_bps': 0.0, 'crowd_up_ratio': 88.0}
    )
    assert evaluate_spread_signal(crowded_launch, options=vol_opts).direction == SignalDirection.NO_TRADE


@pytest.mark.asyncio
async def test_microstructure_cache_preserves_35s_book_span_and_blocks_stale_depth():
    from datetime import timedelta
    from app.integrations.market_data.base import BookTicker, DepthLevel, DepthSnapshot
    from app.services.market_data import MicrostructureDataCache

    cache = MicrostructureDataCache(book_history_size=500, book_history_min_interval_seconds=0.10)
    now = datetime.now(timezone.utc)
    # Burst 1,200 high-frequency bookTicker ticks over 40s (~30/sec) -> downsampling must keep >= 34s span
    for i in range(1200):
        t = now - timedelta(seconds=40.0) + timedelta(seconds=i * (40.0 / 1199.0))
        await cache.add_book_ticker(
            BookTicker('BTCUSDT', 52000.0 + i * 0.01, 5.0, 52000.5 + i * 0.01, 5.0, t, 'BINANCE_SPOT')
        )
    # Add a 30-second-old stale depth snapshot
    stale_depth = DepthSnapshot(
        symbol='BTCUSDT',
        bids=(DepthLevel(52000.0, 100.0),),
        asks=(DepthLevel(52001.0, 1.0),),
        event_time=now - timedelta(seconds=30.0),
        provider='BINANCE_SPOT',
    )
    await cache.add_depth_snapshot(stale_depth)

    hist = await cache.get_book_history('BTCUSDT', lookback_seconds=35.0, reference_time=now)
    span = hist[-1].event_time.timestamp() - hist[0].event_time.timestamp()
    assert span >= 34.0

    snap = await cache.get_snapshot('BTCUSDT', max_book_age_seconds=5.0, max_depth_age_seconds=7.0, reference_time=now)
    # Live book stays fresh; stale depth is suppressed instead of poisoning OBI or killing the book
    assert snap.is_fresh is True
    assert snap.book_ticker is not None
    assert snap.depth_is_fresh is False
    assert snap.depth is None


def test_window_range_bps_falls_back_to_bars_when_series_span_is_short():
    from app.integrations.market_data.five_second_bar import FiveSecondBar
    from app.signals.spread_engine import _PriceSeries, _window_range_bps

    now_ts = 1_700_000_100.0
    # Series only covers 3 seconds (tiny 1 bps wiggle), while 5s bars over 30s moved 20 bps
    short_series = _PriceSeries([
        (now_ts - 3.0, 100.00),
        (now_ts - 1.5, 100.01),
        (now_ts, 100.005),
    ])
    bars = [
        FiveSecondBar(int(now_ts) - 5 * (6 - k), 100.0, 100.20 if k == 2 else 100.02, 100.00, 100.01, 10.0, 1000.0, 5, 5.0, 5.0)
        for k in range(6)
    ]
    rng_30 = _window_range_bps(short_series, bars, now_ts, 30.0)
    assert rng_30 >= 19.5


def test_hard_vetoes_cold_start_lead_balanced_book_and_nan_rejection():
    from datetime import timedelta
    from app.integrations.detrade_spread import SpreadContractOption
    from app.integrations.market_data.base import BookTicker, MarketTick
    from app.signals.spread_engine import build_spread_features

    now = datetime.now(timezone.utc)

    # 1. Cold-start DeTrade (<3s history) must produce 0.0 relative_lead_bps (no phantom lead!)
    bn_books = [
        BookTicker('BTCUSDT', 52000.0, 5.0, 52001.0, 5.0, now - timedelta(seconds=5), 'BINANCE_SPOT'),
        BookTicker('BTCUSDT', 52080.0, 5.0, 52081.0, 5.0, now - timedelta(seconds=0.5), 'BINANCE_SPOT'),
        BookTicker('BTCUSDT', 52080.0, 5.0, 52081.0, 5.0, now, 'BINANCE_SPOT'),
    ]
    dt_ticks_short = [
        MarketTick('BTCUSDT', 52080.0, 1.0, now - timedelta(seconds=0.5), 'DETRADE_INDEX', None),
        MarketTick('BTCUSDT', 52080.0, 1.0, now, 'DETRADE_INDEX', None),
    ]
    cold = build_spread_features(
        'BTC/USD',
        detrade_book=BookTicker('BTC-USD', 52080.0, 10.0, 52080.0, 10.0, now, 'DETRADE_INDEX'),
        detrade_ticks=dt_ticks_short,
        detrade_bars=[],
        binance_book=bn_books[-1],
        binance_depth=None,
        binance_ticks=[],
        binance_bars=[],
        binance_books=bn_books,
        now=now,
    )
    assert cold.relative_lead_bps == 0.0

    # 2. NaN prices must be rejected cleanly
    with pytest.raises(ValueError):
        build_spread_features(
            'BTC/USD',
            detrade_book=None,
            detrade_ticks=[],
            detrade_bars=[],
            binance_book=BookTicker('BTCUSDT', float('nan'), 1.0, float('nan'), 1.0, now, 'BINANCE_SPOT'),
            binance_depth=None,
            binance_ticks=[],
            binance_bars=[],
            now=now,
        )

    # 3. Balanced live book (obi_l5 == 0.0, binance_mid present) must NOT be misread as offline in Mode 1
    opts = [SpreadContractOption('BTC/USD', 30, 5.0, 115.0, 115.0)]
    balanced = SpreadFeatures(
        game_market='BTC/USD', binance_symbol='BTCUSDT', entry_price=53000.0,
        binance_mid=53000.0, binance_microprice=53000.0, detrade_price=53000.0,
        relative_lead_bps=0.0, obi_l5=0.0, tfi_5s=-0.20, tfi_2s=-0.40,
        delta_2s_bps=-0.50, delta_5s_bps=1.0, delta_15s_bps=6.0, delta_30s_bps=7.0,
        fractal_efficiency=0.6, ema_trend='BULLISH',
        realized_15s_move=20.0, realized_30s_move=30.0, realized_60s_move=45.0,
        crowd_up_ratio=None, range_30s_bps=8.0,
    )
    assert evaluate_spread_signal(balanced, options=opts).direction == SignalDirection.NO_TRADE

    # 4. Even maximum Dual-Feed bull score (obi+tfi+lead+basis = 9) MUST be hard-vetoed by Anti-Chase!
    chasing_dual = SpreadFeatures(
        **{
            **balanced.to_dict(),
            'obi_l5': 0.65, 'tfi_5s': 0.70, 'tfi_2s': 0.60,
            'relative_lead_bps': 1.10, 'basis_dislocation_bps': 0.60,
            'delta_2s_bps': 0.80, 'delta_5s_bps': 2.5, 'delta_15s_bps': 6.0, 'delta_30s_bps': 8.0,
        }
    )
    assert evaluate_spread_signal(chasing_dual, options=opts).direction == SignalDirection.NO_TRADE

    # 5. High bull score (7) MUST be hard-vetoed by Falling-Knife Defense!
    knife_dual = SpreadFeatures(
        **{
            **balanced.to_dict(),
            'obi_l5': 0.65, 'tfi_5s': 0.70, 'tfi_2s': 0.60,
            'relative_lead_bps': 0.45, 'basis_dislocation_bps': 0.20,
            'delta_2s_bps': 0.10, 'delta_5s_bps': -0.80, 'delta_15s_bps': -1.50, 'delta_30s_bps': -2.0,
        }
    )
    assert evaluate_spread_signal(knife_dual, options=opts).direction == SignalDirection.NO_TRADE
