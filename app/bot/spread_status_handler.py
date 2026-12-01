"""Owner-only /spread_status command showing Dual-Feed Sync & live DeTrade Spread odds/prices."""
from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.core.config import get_settings
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import (
    SUPPORTED_SPREAD_PAIRS,
    format_price,
    format_spread,
    spread_odds_registry,
)
from app.services.market_data import market_data_service

settings = get_settings()


def _owner_private_chat(update: Update) -> bool:
    return bool(
        settings.owner_telegram_id
        and update.effective_user
        and update.effective_user.id == settings.owner_telegram_id
        and update.effective_chat
        and update.effective_chat.type == 'private'
        and update.effective_chat.id == settings.owner_telegram_id
    )


async def spread_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner_private_chat(update):
        if update.effective_chat:
            await update.effective_chat.send_message('This command is available only in the owner private chat.')
        return

    status = detrade_observer.status_summary()
    bn_status = '🟢 Connected' if market_data_service.connected else '🔴 Reconnecting'
    dt_status = (
        '🟢 Full WS Sync (500ms Index + Live Dynamic Spreads)'
        if status['connected']
        else '🟡 Public REST Fallback (send /set_token for Full WS Sync)'
    )

    lines = [
        '🛰 BCGAME HIGH/LOW SPREAD STATUS\n',
        f'• Binance Spot WS: {bn_status}',
        f'• DeTrade Feed: {dt_status}',
        f'• Engine: {settings.strategy_version}\n',
    ]

    for pair in SUPPORTED_SPREAD_PAIRS:
        p_info = status['pairs'].get(pair) or {}
        price = p_info.get('price')
        age = p_info.get('age_seconds')
        p_str = format_price(price, pair) if price else 'warming up'
        age_str = f' ({age:.1f}s)' if isinstance(age, (int, float)) else ''
        opts = spread_odds_registry.get_options_for_pair(pair)
        opt_parts = [
            f'{o.delay_seconds}s: {format_spread(o.spread, pair)} (+{o.high_odds_pct:.0f}%)'
            for o in opts
        ]
        lines.append(f'🔹 {pair}: {p_str}{age_str}')
        lines.append('   ' + (' | '.join(opt_parts) if opt_parts else 'Closed'))

    if not status['connected']:
        lines.append('\n💡 Tip: Send /set_token <token> to stream live dynamic Spreads & 500ms WS sync.')

    await update.effective_chat.send_message('\n'.join(lines))
