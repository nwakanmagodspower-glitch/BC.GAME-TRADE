"""Owner-only /set_token command handler for 7-day DeTrade Classic High Low JWTs."""
from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_token_provider import detrade_token_provider
from app.services.detrade_token_service import DeTradeTokenService

settings = get_settings()


def _is_owner(update: Update) -> bool:
    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == 'private'
        and settings.owner_telegram_id
        and update.effective_user.id == settings.owner_telegram_id
        and update.effective_chat.id == settings.owner_telegram_id
    )


async def set_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: update the DeTrade WebSocket token at runtime."""
    if not _is_owner(update) or not update.message or not update.effective_user:
        return

    raw_input = ' '.join(context.args or []).strip()
    if not raw_input:
        await update.message.reply_text(
            '🔑 DETRADE 7-DAY TOKEN UPDATE\n\n'
            'Usage: /set_token <paste token or URL>\n\n'
            'You can paste:\n'
            '  • The raw JWT (starts with eyJ…)\n'
            '  • A full WebSocket URL from detrade.com\n'
            '  • A cURL command from DevTools\n\n'
            'The bot will extract, validate, and activate live High Low (type=1) updates automatically.'
        )
        return

    with SessionLocal() as db:
        result = DeTradeTokenService(db).update(raw_input, update.effective_user.id)

    if not result.ok:
        await update.message.reply_text(f'❌ TOKEN REJECTED\n\n{result.error}')
        return

    await update.message.reply_text('⏳ Token accepted — reconnecting Classic High Low stream…')

    if hasattr(detrade_token_provider, '_invalidated'):
        detrade_token_provider._invalidated = False

    await detrade_observer.stop()
    await detrade_observer.start()
    latest = await detrade_observer.probe(timeout_seconds=3.0)

    expiry_str = (
        result.expires_at.strftime('%H:%M UTC on %a %d %b')
        if result.expires_at else 'unknown'
    )
    remaining_str = (
        f'{int(result.remaining_hours or 0)}h {result.remaining_minutes or 0}m'
        if result.remaining_hours is not None else 'unknown'
    )

    conn_status = '🟢 Connected & Live High Low Synced' if (detrade_observer.connected or latest) else '🟡 Saved (Connecting in background…)'

    await update.message.reply_text(
        '✅ DETRADE TOKEN SAVED\n\n'
        f'• Status: {conn_status}\n'
        f'• Valid Until: {expiry_str}\n'
        f'• Remaining: {remaining_str}\n'
        f'• Product: {settings.default_product}\n\n'
        'Run /hl_status to inspect live High Low payouts, Composite Books & open status.'
    )
