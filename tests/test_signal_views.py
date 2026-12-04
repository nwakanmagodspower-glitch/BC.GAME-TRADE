from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.bot import signal_views
from app.models.entities import Signal, SignalDirection, SignalStatus


def button_texts(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


def test_scan_prompt_uses_high_low_spread_and_pair_switcher(monkeypatch):
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading'))
    texts = button_texts(signal_views.build_scan_prompt_keyboard())
    assert texts == ['🚀 Open BC.GAME High Low', '⚡ Scan High Low', '🪙 Switch Pair']
    assert not any('Up/Down' in text for text in texts)


def test_paper_signal_keyboard_has_no_bcgame_execution_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'PAPER')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading'))
    markup = signal_views.build_signal_keyboard(SignalDirection.UP)
    assert '🚀 Open BC.GAME High Low' not in button_texts(markup)


def test_live_directional_signal_shows_high_low_spread_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading'))
    markup = signal_views.build_signal_keyboard(SignalDirection.UP)
    assert '🚀 Open BC.GAME High Low' in button_texts(markup)


def test_no_trade_never_shows_bcgame_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading'))
    markup = signal_views.build_signal_keyboard(SignalDirection.NO_TRADE)
    assert '🚀 Open BC.GAME High Low' not in button_texts(markup)


def test_spread_signal_displays_pair_timer_spread_target_and_payout(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    now = datetime.now(timezone.utc)
    signal = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        strategy_version='HIGH_LOW_V1',
        market='BTC/USD',
        product='BC_HIGH_LOW',
        delay_seconds=30,
        spread_value=0.0,
        payout_pct=85.0,
        reference_entry_price=52840.10,
        target_price=52840.10,
        confidence=65.0,
        entry_at=now,
        expiry_at=now + timedelta(seconds=30),
        features_snapshot={
            '_decision': {
                'quality': 'STRONG',
                'confidence_pct': 65,
                'expected_value': 0.14,
                'entry_window_seconds': 8,
                'regime_label': 'Exhaustion Reversal',
            },
            '_engine': {
                'fresh_venue_count': 5,
                'total_venue_count': 6,
                'composite_obi': 0.44,
                'venue_agreement': 0.80,
            },
        },
    )
    text = signal_views.format_signal(signal)
    assert 'HIGH LOW — BTC/USD (ZERO SPREAD)' in text
    assert '🟢 UP SIGNAL • SELECT 30s (+85%)' in text
    assert '🕒 Entry Time:' in text
    assert 'WAT (Enter within 8s' in text
    assert 'Spread: 0.00' in text
    assert 'Composite: 5/6 books live (OBI +0.44 • 80% aligned)' in text
    assert '🔥 Setup: STRONG • Exhaustion Reversal (Est. Edge +14% EV)' in text
    assert '91%' not in text
    assert 'Finish ABOVE entry (BE 54.1%)' in text
    assert 'Select 30s and tap UP on BC.GAME (BTC/USD) now!' in text
    assert 'Up/Down' not in text


def test_dynamic_entry_window_and_hot_pairs_hint(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    now = datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)

    # 1. 15s fast launch -> 2s dynamic entry window
    sig_15 = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        strategy_version='SPREAD_BREAKOUT_V1',
        market='XRP/USD',
        product='BC_HIGH_LOW_SPREAD',
        delay_seconds=15,
        spread_value=0.00004,
        payout_pct=110.0,
        reference_entry_price=0.9600,
        target_price=0.96004,
        entry_at=now,
        features_snapshot={'_decision': {'entry_window_seconds': 2, 'regime_label': 'Order-Book Launch'}},
    )
    txt_15 = signal_views.format_signal(sig_15)
    assert '22:00:00 → 22:00:02 WAT (Enter within 2s' in txt_15

    # 2. 30s Exhaustion Reversal -> 5s dynamic entry window
    sig_rev = Signal(
        direction=SignalDirection.DOWN,
        status=SignalStatus.ACTIVE,
        strategy_version='SPREAD_BREAKOUT_V1',
        market='BTC/USD',
        product='BC_HIGH_LOW_SPREAD',
        delay_seconds=30,
        spread_value=5.5,
        payout_pct=115.0,
        reference_entry_price=60000.0,
        target_price=59994.5,
        entry_at=now,
        features_snapshot={'_decision': {'entry_window_seconds': 5, 'regime_label': 'Exhaustion Reversal'}},
    )
    txt_rev = signal_views.format_signal(sig_rev)
    assert '22:00:00 → 22:00:05 WAT (Enter within 5s' in txt_rev

    # 3. NO TRADE card surfaces active supported sibling pair (SOL/USD)
    sig_nt = Signal(
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        strategy_version='HIGH_LOW_V1',
        market='BTC/USD',
        product='BC_HIGH_LOW',
        delay_seconds=30,
        spread_value=0.0,
        features_snapshot={
            '_decision': {'quality': 'HOLD / CHOP DETECTED'},
            '_engine': {'hot_pairs': ['SOL/USD']},
        },
    )
    txt_nt = signal_views.format_signal(sig_nt)
    assert '🔥 Active Setup Now: SOL/USD — tap below to Switch & Scan!' in txt_nt

    kb_nt = signal_views.build_signal_keyboard(SignalDirection.NO_TRADE, hot_pairs=['SOL/USD'])
    texts = button_texts(kb_nt)
    assert '🔥 Switch & Scan SOL/USD' in texts
    callbacks = [btn.callback_data for row in kb_nt.inline_keyboard for btn in row]
    assert 'pair:scan:SOL/USD' in callbacks


def test_no_trade_spread_protection_message():
    signal = Signal(
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        strategy_version='SPREAD_BREAKOUT_V1',
        market='BTC/USD',
        product='BC_HIGH_LOW_SPREAD',
        delay_seconds=30,
        spread_value=5.7,
        features_snapshot={'_decision': {'quality': 'SPREAD_TOO_WIDE'}},
    )
    text = signal_views.format_signal(signal)
    assert '⚪ NO TRADE — Spread Protection Active' in text
    assert '5.70' in text


def test_paper_direction_is_explicitly_non_actionable(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'PAPER')
    signal = Signal(
        direction=SignalDirection.DOWN,
        status=SignalStatus.ACTIVE,
        strategy_version='SPREAD_BREAKOUT_V1',
        market='SOL/USD',
        product='BC_HIGH_LOW_SPREAD',
        delay_seconds=15,
        spread_value=0.0027,
        payout_pct=110.0,
        reference_entry_price=73.5000,
        target_price=73.4973,
    )
    text = signal_views.format_signal(signal)
    assert 'PAPER VALIDATION' in text
    assert 'Recorded for PAPER validation only.' in text
