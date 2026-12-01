from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.bot import signal_views
from app.models.entities import Signal, SignalDirection, SignalStatus


def button_texts(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


def test_scan_prompt_uses_high_low_spread_and_pair_switcher(monkeypatch):
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading/spread'))
    texts = button_texts(signal_views.build_scan_prompt_keyboard())
    assert texts == ['🚀 Open High/Low Spread', '⚡ Scan Spread Signal', '🪙 Switch Pair']
    assert not any('Up/Down' in text for text in texts)


def test_paper_signal_keyboard_has_no_bcgame_execution_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'PAPER')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading/spread'))
    markup = signal_views.build_signal_keyboard(SignalDirection.UP)
    assert '🚀 Open High/Low Spread' not in button_texts(markup)


def test_live_directional_signal_shows_high_low_spread_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading/spread'))
    markup = signal_views.build_signal_keyboard(SignalDirection.UP)
    assert '🚀 Open High/Low Spread' in button_texts(markup)


def test_no_trade_never_shows_bcgame_link(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    monkeypatch.setattr(signal_views, 'bcgame_adapter', SimpleNamespace(spread_url='https://bc.game/trading/spread'))
    markup = signal_views.build_signal_keyboard(SignalDirection.NO_TRADE)
    assert '🚀 Open High/Low Spread' not in button_texts(markup)


def test_spread_signal_displays_pair_timer_spread_target_and_payout(monkeypatch):
    monkeypatch.setattr(signal_views.settings, 'signal_mode', 'LIVE')
    now = datetime.now(timezone.utc)
    signal = Signal(
        direction=SignalDirection.UP,
        status=SignalStatus.ACTIVE,
        strategy_version='SPREAD_BREAKOUT_V1',
        market='XRP/USD',
        product='BC_HIGH_LOW_SPREAD',
        delay_seconds=30,
        spread_value=0.00006,
        payout_pct=115.0,
        reference_entry_price=0.96150,
        target_price=0.96156,
        confidence=91.0,
        entry_at=now,
        expiry_at=now + timedelta(seconds=30),
        features_snapshot={
            '_decision': {
                'quality': 'STRONG',
                'confidence_pct': 91,
                'regime_label': 'Order-Flow Breakout',
            },
        },
    )
    text = signal_views.format_signal(signal)
    assert 'HIGH/LOW SPREAD — XRP/USD' in text
    assert '🟢 UP SIGNAL • SELECT 30s (+115%)' in text
    assert '🕒 Entry Time:' in text
    assert 'WAT (Enter within 3s' in text
    assert 'Spread to Beat: 0.00006' in text
    assert '≥ $0.96156' in text
    assert 'Select 30s and tap UP on BC.GAME (XRP/USD) now!' in text
    assert 'Up/Down' not in text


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
