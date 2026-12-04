"""Owner-only /hl_status (and /spread_status alias) showing Multi-Exchange Composite & DeTrade High Low status."""
from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.core.config import get_settings
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import (
    SUPPORTED_SPREAD_PAIRS,
    format_duration_label,
    format_price,
    spread_odds_registry,
)
from app.integrations.market_data.composite_book import composite_orderbook_service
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
    comp = composite_orderbook_service.status_summary()
    conn = comp.get('connected') or {}

    bn_status = '🟢 Connected' if market_data_service.connected else '🔴 Reconnecting'
    dt_status = (
        '🟢 Full WS Sync (500ms Index + Live type=1 Payouts)'
        if status['connected']
        else '🟡 Public REST Fallback (send /set_token for Full WS Sync)'
    )
    comp_line = (
        f'BFut {"🟢" if conn.get("binance_fut") else "🔴"} | '
        f'OKX {"🟢" if conn.get("okx") else "🔴"} | '
        f'BybitS {"🟢" if conn.get("bybit_spot") else "🔴"} | '
        f'BybitF {"🟢" if conn.get("bybit_fut") else "🔴"}'
    )

    lines = [
        '🛰 BCGAME CLASSIC HIGH LOW STATUS (ZERO SPREAD)\n',
        f'• Binance Spot WS: {bn_status}',
        f'• Composite Books: {comp_line}',
        f'• DeTrade Feed (type=1): {dt_status}',
        f'• Engine: {settings.strategy_version}\n',
    ]

    for pair in SUPPORTED_SPREAD_PAIRS:
        p_info = status['pairs'].get(pair) or {}
        price = p_info.get('price')
        age = p_info.get('age_seconds')
        p_str = format_price(price, pair) if price else 'warming up'
        age_str = f' ({age:.1f}s)' if isinstance(age, (int, float)) else ''
        is_open = spread_odds_registry.is_pair_online(pair)
        opts = spread_odds_registry.get_options_for_pair(pair, include_closed=True)
        opt_parts = [
            f'{format_duration_label(o.delay_seconds)}: +{o.high_odds_pct:.0f}%'
            for o in opts
        ]
        state_badge = '🟢 OPEN' if is_open else '🔒 CLOSED'
        lines.append(f'🔹 {pair} [{state_badge}]: {p_str}{age_str}')
        if is_open:
            lines.append('   ' + (' | '.join(opt_parts) if opt_parts else 'No contracts'))
        else:
            lines.append(
                '   '
                + spread_odds_registry.format_closed_reason(
                    pair,
                    tz_offset_hours=settings.display_timezone_offset_hours,
                    tz_label=settings.display_timezone_label,
                )
            )
            if opt_parts:
                lines.append('   Last odds: ' + ' | '.join(opt_parts))

    if not status['connected']:
        lines.append('\n💡 Tip: Send /set_token <token> to stream live type=1 Payouts & 500ms WS sync.')

    await update.effective_chat.send_message('\n'.join(lines))
