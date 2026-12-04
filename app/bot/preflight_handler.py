from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import get_pair_spec
from app.integrations.market_data.composite_book import composite_orderbook_service
from app.services.admin_ops import AdminOpsService
from app.services.market_data import market_data_service
from app.services.signal_intelligence import signal_intelligence_service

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


async def preflight_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only, read-only readiness check for High/Low Spread live sessions."""
    if not _owner_private_chat(update):
        if update.effective_chat:
            await update.effective_chat.send_message(
                'This command is available only in the owner private chat.'
            )
        return

    with SessionLocal() as db:
        signals_enabled = AdminOpsService(db).get_bool(
            AdminOpsService.SIGNALS_ENABLED_KEY,
            default=settings.signals_enabled,
        )

    spec = get_pair_spec(settings.game_market)
    snapshot = await market_data_service.cache.get_snapshot(
        spec.binance_symbol,
        settings.market_data_max_age_seconds,
    )
    candles = await market_data_service.get_cached_candles(spec.binance_symbol)
    dt_snap = detrade_observer.get_index_snapshot(settings.game_market, max_age_seconds=6.0)

    binance_ready = bool(snapshot and snapshot.fresh)
    detrade_ready = bool(dt_snap and dt_snap.is_fresh)
    recording_ready = (
        settings.signal_mode.upper() == 'LIVE'
        and signals_enabled
        and (binance_ready or detrade_ready)
    )

    market_age = f'{snapshot.age_seconds:.3f}s' if snapshot else 'n/a'
    engine = signal_intelligence_service.operational_status()
    compute_ms = engine['last_compute_duration_ms']
    compute_text = f'{compute_ms} ms' if compute_ms is not None else 'not scanned since startup'
    dual_ws = 'FULL WS SYNC' if detrade_observer.connected else 'REST FALLBACK (/set_token recommended)'
    comp_conn = composite_orderbook_service.status_summary().get('connected') or {}
    comp_up = sum(1 for v in comp_conn.values() if v) + (1 if binance_ready else 0)

    await update.effective_chat.send_message(
        '🎬 CLASSIC HIGH LOW PREFLIGHT (ZERO SPREAD)\n\n'
        f'Verdict: {"READY TO SCAN" if recording_ready else "WAIT — NOT READY"}\n'
        f'Signals: {"ON" if signals_enabled else "OFF"} • Mode: {settings.signal_mode.upper()}\n'
        f'Binance {spec.binance_symbol}: {"FRESH" if binance_ready else "WARMING UP"} • age {market_age}\n'
        f'Multi-Exchange Feeds: {comp_up}/5 sockets active (Spot+Fut+OKX+Bybit)\n'
        f'DeTrade Index ({settings.game_market}): {"FRESH" if detrade_ready else "WARMING UP"} ({dual_ws})\n'
        f'1m Context Candles: {"READY" if candles else "OPTIONAL"}\n'
        f'Last prediction compute: {compute_text}\n\n'
        'Zero-spread High Low (type=1) + Two-Stage 👀 GET READY → 🟢 ENTER alerts active.'
    )
