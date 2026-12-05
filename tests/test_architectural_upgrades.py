import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.bot import handlers, signal_views
from app.core.database import Base
from app.models.entities import OnboardingStep, Signal, SignalDirection, SignalStatus, User, UserStatus
from app.services.lead_funnel_scheduler import LeadFunnelScheduler
from app.services.onboarding import OnboardingService
from app.services.user_signals import UserSignalService
from app.signals.spread_engine import SpreadFeatures, evaluate_spread_signal


def make_test_db():
    engine = create_engine('sqlite+pysqlite:///:memory:')
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


# ==========================================
# TASK 1: Lead Drop-off & Channel Gate Tests
# ==========================================

def test_user_funnel_step_and_fbclid_initialization():
    db = make_test_db()
    service = OnboardingService(db)
    tg_user = SimpleNamespace(id=111, username='lead1', first_name='LeadOne')

    # 1. Create user with fbclid
    user = service.get_or_create_user(tg_user, fbclid='fb.1.12345678')
    assert user.funnel_step == '1_STARTED'
    assert user.fbclid == 'fb.1.12345678'
    assert user.step_updated_at is not None
    assert user.consecutive_wins == 0

    # 2. Advance to 2_CHANNEL_JOINED
    service.set_funnel_step(user, '2_CHANNEL_JOINED')
    assert user.funnel_step == '2_CHANNEL_JOINED'

    # 3. Enter BCGAME User ID -> advances to 3_UID_SUBMITTED
    service.set_bcgame_user_id(user, '98765432')
    assert user.funnel_step == '3_UID_SUBMITTED'

    # 4. Review & approve -> advances to 4_VIP_APPROVED
    service.set_profile_proof(user, 'profile_file_id')
    service.add_deposit_proof(user, 'deposit_file_id')
    req = service.submit(user)

    # Simulate packet delivery
    from app.models.entities import VerificationDelivery, VerificationDeliveryStatus
    deliv = db.scalar(select(VerificationDelivery).where(VerificationDelivery.verification_request_id == req.id))
    deliv.status = VerificationDeliveryStatus.SENT
    db.commit()

    _, approved_user, _ = service.review(req.id, admin_id=999, action='approve')
    assert approved_user.funnel_step == '4_VIP_APPROVED'


@pytest.mark.asyncio
async def test_start_captures_fbclid_from_payload(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr(handlers, 'SessionLocal', session_factory)
    monkeypatch.setattr(handlers.settings, 'telegram_channel_id', None)  # Gate open

    class DummyChat:
        def __init__(self):
            self.messages = []
            self.videos = []
        async def send_message(self, text, reply_markup=None, **kwargs):
            self.messages.append(text)
        async def send_video(self, video, caption=None, **kwargs):
            self.videos.append(video)

    chat = DummyChat()
    tg_user = SimpleNamespace(id=222, username='lead2', first_name='LeadTwo')
    update = SimpleNamespace(effective_user=tg_user, effective_chat=chat)
    context = SimpleNamespace(args=['fbclid_AbCdEf123456'])

    await handlers.start(update, context)
    saved_user = db.scalar(select(User).where(User.telegram_user_id == 222))
    assert saved_user is not None
    assert saved_user.fbclid == 'AbCdEf123456'


@pytest.mark.asyncio
async def test_channel_gate_blocks_non_members(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr(handlers, 'SessionLocal', session_factory)
    monkeypatch.setattr(handlers.settings, 'telegram_channel_id', '-1009999999')
    monkeypatch.setattr(handlers.settings, 'telegram_channel_invite_link', 'https://t.me/testvip')

    class MockBot:
        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status='left')

    class DummyChat:
        def __init__(self):
            self.messages = []
            self.markups = []
        async def send_message(self, text, reply_markup=None, **kwargs):
            self.messages.append(text)
            self.markups.append(reply_markup)

    chat = DummyChat()
    tg_user = SimpleNamespace(id=333, username='lead3', first_name='LeadThree')
    update = SimpleNamespace(effective_user=tg_user, effective_chat=chat)
    context = SimpleNamespace(args=[], bot=MockBot())

    await handlers.start(update, context)
    assert len(chat.messages) == 1
    assert 'Official VIP Trading Community' in chat.messages[0]
    # Verify only single join channel button exists (no verify button)
    markup = chat.markups[0]
    assert len(markup.inline_keyboard) == 1
    assert len(markup.inline_keyboard[0]) == 1
    assert markup.inline_keyboard[0][0].text == '📢 Enter Official VIP Community'


@pytest.mark.asyncio
async def test_chat_member_update_auto_unlocks_on_join(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr(handlers, 'SessionLocal', session_factory)
    monkeypatch.setattr(handlers.settings, 'telegram_channel_id', '-1009999999')

    sent_messages = []
    class MockBot:
        async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
            sent_messages.append((chat_id, text, reply_markup))

    tg_user = SimpleNamespace(id=444, username='lead4', first_name='LeadFour', is_bot=False)
    update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-1009999999, username='testchannel'),
            old_chat_member=SimpleNamespace(status='left'),
            new_chat_member=SimpleNamespace(status='member', user=tg_user),
        )
    )
    context = SimpleNamespace(bot=MockBot())

    await handlers.chat_member_update(update, context)

    # User in DB should now be 2_CHANNEL_JOINED
    saved_user = db.scalar(select(User).where(User.telegram_user_id == 444))
    assert saved_user is not None
    assert saved_user.funnel_step == '2_CHANNEL_JOINED'
    # And onboarding welcome was sent directly to private chat
    assert len(sent_messages) >= 1
    assert sent_messages[0][0] == 444
    assert 'Welcome LeadFour!' in sent_messages[0][1]
    assert 'trading style' in sent_messages[0][1].lower()
    # Keyboards include realistic risk-managed trading style choices
    buttons = [b.text for row in sent_messages[0][2].inline_keyboard for b in row]
    assert '🛡️ Conservative (Small Flat Stakes)' in buttons


@pytest.mark.asyncio
async def test_lead_funnel_scheduler_sends_reminders(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr('app.services.lead_funnel_scheduler.SessionLocal', session_factory)

    now = datetime.now(timezone.utc)
    # Lead 1: started 40 mins ago
    u1 = User(telegram_user_id=1001, first_name='U1', funnel_step='1_STARTED', step_updated_at=now - timedelta(minutes=40))
    # Lead 2: channel joined 5 hours ago
    u2 = User(telegram_user_id=1002, first_name='U2', funnel_step='2_CHANNEL_JOINED', step_updated_at=now - timedelta(hours=5))
    # Lead 3: uid submitted 20 hours ago
    u3 = User(telegram_user_id=1003, first_name='U3', funnel_step='3_UID_SUBMITTED', step_updated_at=now - timedelta(hours=20))
    db.add_all([u1, u2, u3])
    db.commit()

    reminders_sent = []
    class MockBot:
        async def send_message(self, chat_id, text, **kwargs):
            reminders_sent.append((chat_id, text))

    scheduler = LeadFunnelScheduler()
    count = await scheduler.check_and_send_reminders(MockBot())
    assert count == 3
    assert len(reminders_sent) == 3

    # Running a second time should not spam because last_reminded_step was set
    count2 = await scheduler.check_and_send_reminders(MockBot())
    assert count2 == 0


# ==========================================
# TASK 2: Spread Protection & Chop Filters
# ==========================================

def test_spread_protection_and_chop_filters_format_cleanly():
    from app.integrations.detrade_spread import SpreadContractOption

    # 1. Explicit legacy spread > 0 protection still formats cleanly
    tight_vol_features = SpreadFeatures(
        game_market='BTC/USD',
        binance_symbol='BTCUSDT',
        entry_price=95000.0,
        binance_mid=95000.0,
        binance_microprice=95000.0,
        detrade_price=95000.0,
        relative_lead_bps=1.2,
        obi_l5=0.35,
        tfi_5s=0.40,
        delta_2s_bps=0.8,
        delta_5s_bps=1.6,
        delta_15s_bps=2.5,
        delta_30s_bps=3.0,
        fractal_efficiency=0.7,
        ema_trend='BULLISH',
        realized_15s_move=2.0,
        realized_30s_move=3.0,   # < 1.20x BTC 30s spread (7.0)
        realized_60s_move=4.0,
        crowd_up_ratio=0.52,
    )
    legacy_opts = [SpreadContractOption('BTC/USD', 30, 7.0, 115.0, 115.0)]
    spread_decision = evaluate_spread_signal(tight_vol_features, options=legacy_opts)
    assert spread_decision.direction == SignalDirection.NO_TRADE
    assert spread_decision.quality == 'SPREAD_TOO_WIDE'

    spread_sig = Signal(
        market='BTC/USD',
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        delay_seconds=30,
        spread_value=7.0,
        status_reason=spread_decision.reason,
        features_snapshot={'_decision': spread_decision.to_dict()},
    )
    formatted_spread = signal_views.format_signal(spread_sig)
    assert '⏸️ BTC/USD — NO TRADE' in formatted_spread
    assert 'spread' not in formatted_spread.lower()

    # 2. Classic High Low (zero spread) blocks frozen DEAD_FLAT ticks
    flat_features = SpreadFeatures(
        **{**tight_vol_features.to_dict(), 'realized_15s_move': 0.5, 'realized_30s_move': 0.5, 'realized_60s_move': 0.5, 'range_30s_bps': 0.10, 'range_60s_bps': 0.10}
    )
    flat_dec = evaluate_spread_signal(flat_features)
    assert flat_dec.direction == SignalDirection.NO_TRADE
    assert flat_dec.quality == 'DEAD_FLAT'

    chop_features = SpreadFeatures(
        game_market='SOL/USD',
        binance_symbol='SOLUSDT',
        entry_price=68.5000,
        binance_mid=68.5000,
        binance_microprice=68.5000,
        detrade_price=68.5000,
        relative_lead_bps=0.02,
        obi_l5=0.01,
        tfi_5s=-0.02,
        delta_2s_bps=0.05,
        delta_5s_bps=0.04,
        delta_15s_bps=-0.05,
        delta_30s_bps=0.02,
        fractal_efficiency=0.18,
        ema_trend='NEUTRAL',
        realized_15s_move=0.020,
        realized_30s_move=0.032,
        realized_60s_move=0.048,
        crowd_up_ratio=0.50,
    )
    chop_decision = evaluate_spread_signal(chop_features)
    assert chop_decision.direction == SignalDirection.NO_TRADE
    assert chop_decision.quality == 'HOLD / CHOP DETECTED'

    chop_sig = Signal(
        market='SOL/USD',
        direction=SignalDirection.NO_TRADE,
        status=SignalStatus.NO_TRADE,
        status_reason=chop_decision.reason,
        features_snapshot={'_decision': chop_decision.to_dict()},
    )
    formatted_chop = signal_views.format_signal(chop_sig)
    assert '⏸️ SOL/USD — NO TRADE' in formatted_chop
    assert 'No clear setup right now' in formatted_chop
    assert 'spread' not in formatted_chop.lower()


@pytest.mark.asyncio
async def test_no_cooldown_by_default_and_unlimited_spread_scans(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr(handlers, 'SessionLocal', session_factory)
    monkeypatch.setattr('app.services.user_signals.settings.signal_mode', 'LIVE')
    monkeypatch.setattr('app.services.user_signals.settings.signals_enabled', True)

    user = User(
        telegram_user_id=777,
        status=UserStatus.APPROVED,
        funnel_step='4_VIP_APPROVED',
        consecutive_wins=2,
    )
    db.add(user)
    db.commit()

    query = SimpleNamespace(
        from_user=SimpleNamespace(id=777),
        data='discipline:win:10',
        answer=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handlers.session_discipline_callback(SimpleNamespace(callback_query=query), SimpleNamespace())
    db.refresh(user)
    assert user.consecutive_wins == 0
    assert user.session_cooldown_until is None
    query.message.reply_text.assert_called_once()
    msg = query.message.reply_text.call_args[0][0]
    assert 'Your terminal remains 100% unlocked' in msg


# ==========================================
# TASK 5: Full Architectural Integrity Tests
# ==========================================

@pytest.mark.asyncio
async def test_chat_member_update_dispatches_meta_lead_event(monkeypatch):
    db = make_test_db()
    session_factory = sessionmaker(bind=db.bind)
    monkeypatch.setattr(handlers, 'SessionLocal', session_factory)
    monkeypatch.setattr(handlers.settings, 'telegram_channel_id', -1001234567890)

    capi_events = []
    async def mock_send_lead_event(user, **kwargs):
        capi_events.append(('Lead', user.telegram_user_id))
        return {'status': 'success'}
    monkeypatch.setattr(handlers.meta_capi_service, 'send_lead_event', mock_send_lead_event)

    user = User(
        telegram_user_id=888111,
        first_name='LeadTester',
        funnel_step='1_STARTED',
        status=UserStatus.PENDING,
    )
    db.add(user)
    db.commit()

    update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-1001234567890, username=None),
            old_chat_member=SimpleNamespace(status='left'),
            new_chat_member=SimpleNamespace(
                status='member',
                user=SimpleNamespace(id=888111, first_name='LeadTester', username='lead_test', is_bot=False),
            ),
        )
    )

    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(), send_video=AsyncMock()))
    await handlers.chat_member_update(update, context)

    db.refresh(user)
    assert user.funnel_step == '2_CHANNEL_JOINED'
    assert len(capi_events) == 1
    assert capi_events[0] == ('Lead', 888111)


@pytest.mark.asyncio
async def test_last_touch_fbclid_attribution():
    from app.services.onboarding import OnboardingService
    db = make_test_db()
    service = OnboardingService(db)

    tg_user = SimpleNamespace(id=999222, username='ad_user', first_name='AdTrader')
    # Day 1: User visits from ad campaign 1
    user = service.get_or_create_user(tg_user, fbclid='fbclid_campaign_1')
    assert user.fbclid == 'fbclid_campaign_1'

    # Day 2: User returns via retargeting campaign 2 before approval
    user2 = service.get_or_create_user(tg_user, fbclid='fbclid_retargeting_2')
    assert user2.fbclid == 'fbclid_retargeting_2'

    # Once approved, fbclid is locked
    user2.status = UserStatus.APPROVED
    db.commit()

    user3 = service.get_or_create_user(tg_user, fbclid='fbclid_third_touch')
    assert user3.fbclid == 'fbclid_retargeting_2'


