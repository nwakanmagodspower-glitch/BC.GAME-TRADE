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

    bn_ok = bool(market_data_service.connected)
    bn_status = '🟢 Live' if bn_ok else '🔴 Reconnecting'
    dt_status = (
        '🟢 WS Synced (500ms Index)'
        if status['connected']
        else '🟡 REST Fallback (/set_token)'
    )
    sockets_up = sum(1 for v in conn.values() if v) + (1 if bn_ok else 0)
    books_up = (
        (1 if bn_ok else 0)
        + (1 if conn.get('binance_fut') else 0)
        + (2 if conn.get('okx') else 0)
        + (1 if conn.get('bybit_spot') else 0)
        + (1 if conn.get('bybit_fut') else 0)
    )

    lines = [
        '<b>🛰️ BC.GAME CLASSIC HIGH LOW</b>',
        '<i>Live Engine Status</i>\n',
        f'• Binance Spot: {bn_status}',
        f'• Order Books ({sockets_up}/5 sockets • {books_up}/6 L5):',
        f'   Binance Fut {"🟢" if conn.get("binance_fut") else "🔴"} | OKX Spot+Swap {"🟢" if conn.get("okx") else "🔴"}',
        f'   Bybit Spot {"🟢" if conn.get("bybit_spot") else "🔴"} | Bybit Fut {"🟢" if conn.get("bybit_fut") else "🔴"}',
        f'• DeTrade Index: {dt_status}',
        f'• Engine: <code>{settings.strategy_version}</code>',
    ]

    from datetime import datetime, timedelta, timezone
    now_dt = datetime.now(timezone.utc)
    tz_off = int(settings.display_timezone_offset_hours)
    tz_lbl = settings.display_timezone_label or 'UTC'
    local_tz = timezone(timedelta(hours=tz_off))

    for pair in SUPPORTED_SPREAD_PAIRS:
        p_info = status['pairs'].get(pair) or {}
        price = p_info.get('price')
        age = p_info.get('age_seconds')
        p_str = format_price(price, pair) if price else 'warming up'
        age_str = f' ({age:.1f}s)' if isinstance(age, (int, float)) else ''
        is_open = spread_odds_registry.is_pair_online(pair, now=now_dt)
        opts = spread_odds_registry.get_options_for_pair(pair, include_closed=True)
        opt_parts = []
        min_pay = float(getattr(settings, 'high_low_min_payout_pct', 75.0))
        for o in opts:
            lbl = format_duration_label(o.delay_seconds)
            best_p = max(o.high_odds_pct, o.low_odds_pct)
            if best_p < min_pay:
                note = f' (paused &lt;{min_pay:.0f}%)'
            elif o.delay_seconds == 60 and best_p < 80.0:
                note = ' (extreme only)'
            else:
                note = ''
            opt_parts.append(f'{lbl}: +{o.high_odds_pct:.0f}%{note}')
        state_badge = '🟢 OPEN' if is_open else '🔒 CLOSED'
        sync_tag = 'live' if spread_odds_registry.is_live_synced(pair) else 'baseline'
        lines.append('')
        lines.append(f'🔹 <b>{pair}</b> [{state_badge}] — {p_str}{age_str}')
        if is_open:
            lines.append(f'   Payouts ({sync_tag}): ' + (' | '.join(opt_parts) if opt_parts else 'No contracts'))
        else:
            reopen = spread_odds_registry.get_reopen_time(pair, now=now_dt)
            if reopen is not None:
                rem_s = max(0, int((reopen - now_dt).total_seconds()))
                hrs, rem = divmod(rem_s, 3600)
                mins = rem // 60
                eta = f'{hrs}h {mins:02d}m' if hrs > 0 else f'{mins}m'
                lines.append(
                    f'   Reopens: {reopen.astimezone(local_tz).strftime("%H:%M")} {tz_lbl} '
                    f'({reopen.strftime("%H:%M")} UTC • in {eta})'
                )
            else:
                lines.append('   Orders are currently paused on BC.GAME.')
            if opt_parts:
                lines.append(f'   Last odds ({sync_tag}): ' + ' | '.join(opt_parts))

    if not status['connected']:
        lines.append('\n💡 Tip: Send <code>/set_token &lt;token&gt;</code> for live 500ms WS sync & payouts.')

    payload = '\n'.join(lines)
    try:
        await update.effective_chat.send_message(
            payload,
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
    except TypeError:
        await update.effective_chat.send_message(payload)
