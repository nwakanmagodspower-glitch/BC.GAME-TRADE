from datetime import datetime, timezone
import pytest
from app.models.entities import Signal, SignalDirection, SignalStatus
from app.services.trading_stats import get_performance_stats, format_stats_message
from app.integrations.detrade_observer import DeTradeObserver


class DummyDB:
    def __init__(self, signals):
        self._signals = signals

    def scalars(self, stmt):
        class Result:
            def __init__(self, items):
                self._items = items
            def all(self):
                return self._items
        return Result(self._signals)


def test_trading_stats_calculation():
    now = datetime.now(timezone.utc)
    signals = [
        Signal(
            direction=SignalDirection.UP,
            status=SignalStatus.WIN,
            created_at=now,
            reference_entry_price=100.0,
            reference_expiry_price=105.0,
        ),
        Signal(
            direction=SignalDirection.DOWN,
            status=SignalStatus.WIN,
            created_at=now,
            reference_entry_price=100.0,
            reference_expiry_price=95.0,
        ),
        Signal(
            direction=SignalDirection.UP,
            status=SignalStatus.LOSS,
            created_at=now,
            reference_entry_price=100.0,
            reference_expiry_price=98.0,
        ),
        Signal(
            direction=SignalDirection.NO_TRADE,
            status=SignalStatus.NO_TRADE,
            created_at=now,
        ),
    ]

    stats = get_performance_stats(DummyDB(signals))
    today = stats['today']
    assert today['total'] == 4
    assert today['directional'] == 3
    assert today['no_trade'] == 1
    assert today['wins'] == 2
    assert today['losses'] == 1
    assert abs(today['win_rate'] - 66.67) < 0.1

    msg = format_stats_message(stats)
    assert 'BCGAME AI 5S PERFORMANCE STATS' in msg
    assert '66.7%' in msg


@pytest.mark.asyncio
async def test_notify_owner_token_alert_rate_limiting():
    obs = DeTradeObserver()
    obs._last_expiry_alert_monotonic = 0.0

    # First call sets the timestamp
    await obs.notify_owner_token_alert('test')
    t1 = obs._last_expiry_alert_monotonic
    assert t1 > 0.0

    # Second immediate call is rate limited (timestamp doesn't change)
    await obs.notify_owner_token_alert('test')
    assert obs._last_expiry_alert_monotonic == t1


def test_approved_menu_admin_vs_user():
    from app.bot.handlers import _approved_menu, STATS_BUTTON, SIGNAL_BUTTON, HELP_BUTTON, SUPPORT_BUTTON
    user_menu = _approved_menu(is_admin=False)
    user_buttons = [b.text for row in user_menu.keyboard for b in row]
    assert STATS_BUTTON not in user_buttons
    assert SIGNAL_BUTTON in user_buttons
    assert HELP_BUTTON in user_buttons
    assert SUPPORT_BUTTON in user_buttons

    admin_menu = _approved_menu(is_admin=True)
    admin_buttons = [b.text for row in admin_menu.keyboard for b in row]
    assert STATS_BUTTON in admin_buttons


@pytest.mark.asyncio
async def test_stats_command_admin_only(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.bot.handlers import stats_command
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, 'owner_telegram_id', 12345)

    chat = AsyncMock()
    user = SimpleNamespace(id=99999)
    update = SimpleNamespace(effective_chat=chat, effective_user=user)
    await stats_command(update, None)
    chat.send_message.assert_called_once()
    assert 'reserved for administrators' in chat.send_message.call_args[0][0]

