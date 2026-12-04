from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import text
from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, Update

from app.bot.application import build_telegram_application
from app.core.config import get_settings
from app.core.database import SessionLocal, engine
from app.core.startup import validate_settings
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import SUPPORTED_SPREAD_PAIRS, get_pair_spec
from app.integrations.detrade_token_provider import detrade_token_provider, usable_detrade_token
from app.integrations.market_data.composite_book import composite_orderbook_service
from app.services.background_coordinator import background_job_coordinator
from app.services.broadcast_worker import broadcast_worker
from app.services.detrade_token_service import DETRADE_TOKEN_KEY
from app.services.lead_funnel_scheduler import lead_funnel_scheduler
from app.services.market_data import market_data_service
from app.services.retention_cleanup import retention_cleanup_service
from app.services.signal_intelligence import signal_intelligence_service
from app.services.signal_worker import signal_lifecycle_worker
from app.services.verification_delivery_worker import verification_delivery_worker
from app.services.webhook_backpressure import telegram_update_user_id, webhook_backpressure
from app.services.webhook_receipts import WebhookReceiptService
from app.services.worker_status import get_worker_status

settings = get_settings()
startup_check = validate_settings(settings)
telegram_app = build_telegram_application()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not startup_check.ok:
        logging.getLogger('app.main').error(
            'Pending environment configuration: %s',
            '; '.join(startup_check.errors),
        )

    binance_symbols = [spec.binance_symbol for spec in SUPPORTED_SPREAD_PAIRS.values()]
    await market_data_service.start_multi(binance_symbols)
    await composite_orderbook_service.start()

    if hasattr(detrade_token_provider, 'set_db_token_getter'):
        from app.models.entities import RuntimeSetting as _RS

        def _db_token_getter():
            try:
                with SessionLocal() as _db:
                    row = _db.get(_RS, DETRADE_TOKEN_KEY)
                    return row.value if row else None
            except Exception:
                return None

        detrade_token_provider.set_db_token_getter(_db_token_getter)

    await detrade_observer.start()
    if settings.run_background_jobs:
        await background_job_coordinator.start()
        from app.services.worker_heartbeat import worker_heartbeat_service
        from app.worker import _critical_worker_health

        worker_heartbeat_service.health_provider = _critical_worker_health
        await worker_heartbeat_service.start()
    if telegram_app is not None and startup_check.ok:
        await telegram_app.initialize()
        await telegram_app.start()
        try:
            await telegram_app.bot.set_my_commands(
                [BotCommand('start', 'Open Classic High Low AI menu')],
                scope=BotCommandScopeDefault(),
            )
            if settings.owner_telegram_id:
                await telegram_app.bot.set_my_commands(
                    [
                        BotCommand('start', 'Open Classic High Low AI menu'),
                        BotCommand('hl_status', 'Live sockets, books & open/closed markets'),
                        BotCommand('preflight', 'Read-only live session readiness check'),
                        BotCommand('admin', 'Owner control panel & validation stats'),
                        BotCommand('set_token', 'Update 7-day DeTrade WS token'),
                        BotCommand('approve', 'Fast-track approve a user'),
                        BotCommand('suspend', 'Suspend a user by Telegram ID'),
                        BotCommand('restore', 'Restore a suspended user'),
                        BotCommand('broadcast', 'Draft an approved-user broadcast'),
                    ],
                    scope=BotCommandScopeChat(chat_id=settings.owner_telegram_id),
                )
        except Exception as exc:
            logging.getLogger('app.main').warning('Unable to sync Telegram command menu: %s', exc)
        await lead_funnel_scheduler.start(telegram_app.bot)
    try:
        yield
    finally:
        if getattr(lead_funnel_scheduler, '_running', False):
            await lead_funnel_scheduler.stop()
        if telegram_app is not None and getattr(telegram_app, 'running', False):
            await telegram_app.stop()
            await telegram_app.shutdown()
        if settings.run_background_jobs:
            from app.services.worker_heartbeat import worker_heartbeat_service

            await worker_heartbeat_service.stop()
            await background_job_coordinator.stop()
        await detrade_observer.stop()
        await composite_orderbook_service.stop()
        await market_data_service.stop()


_production = settings.app_env.lower() == 'production'
app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url=None if _production else '/docs',
    redoc_url=None if _production else '/redoc',
    openapi_url=None if _production else '/openapi.json',
)


def _worker_heartbeat_status() -> dict:
    try:
        with SessionLocal() as db:
            status = get_worker_status(db)
            return {
                'seen': status.seen,
                'fresh': status.fresh,
                'healthy': status.healthy,
                'age_seconds': round(status.age_seconds, 3) if status.age_seconds is not None else None,
                'last_heartbeat': status.last_heartbeat,
                'components': status.components,
            }
    except Exception:
        return {
            'seen': False,
            'fresh': False,
            'healthy': False,
            'age_seconds': None,
            'last_heartbeat': None,
            'error_code': 'database_unavailable',
        }


@app.get('/health')
async def health():
    default_spec = get_pair_spec(settings.game_market)
    snapshot = await market_data_service.cache.get_snapshot(
        default_spec.binance_symbol,
        settings.market_data_max_age_seconds,
    )
    candles = await market_data_service.get_cached_candles(default_spec.binance_symbol)
    recent_trade_count, recent_trade_span = await market_data_service.cache.get_trade_window_metrics(
        default_spec.binance_symbol,
        settings.signal_trade_flow_lookback_seconds,
    )
    cleanup_result = retention_cleanup_service.last_result
    candle_refresh_age = await market_data_service.cache.get_candle_refresh_age_seconds(
        default_spec.binance_symbol
    )
    binance_pairs_status: dict[str, dict] = {}
    for pair_key, pair_spec in SUPPORTED_SPREAD_PAIRS.items():
        ms_snap = await market_data_service.microstructure_cache.get_snapshot(
            pair_spec.binance_symbol,
            max_book_age_seconds=max(float(settings.market_data_max_age_seconds), 5.0),
            max_depth_age_seconds=max(float(settings.market_data_max_age_seconds), 5.0) + 2.0,
            trade_lookback_seconds=15.0,
        )
        bh = await market_data_service.microstructure_cache.get_book_history(
            pair_spec.binance_symbol,
            lookback_seconds=35.0,
        )
        bh_span = round(bh[-1].event_time.timestamp() - bh[0].event_time.timestamp(), 1) if len(bh) >= 2 else 0.0
        binance_pairs_status[pair_key] = {
            'book_fresh': ms_snap.is_fresh,
            'book_age_s': round(ms_snap.book_ticker_age_seconds, 3) if ms_snap.book_ticker_age_seconds is not None else None,
            'depth_fresh': ms_snap.depth_is_fresh,
            'depth_age_s': round(ms_snap.depth_age_seconds, 3) if ms_snap.depth_age_seconds is not None else None,
            'book_history_span_s': bh_span,
            'trades_15s': len(ms_snap.recent_ticks),
        }

    auth_configured = bool(
        detrade_observer.connected
        or usable_detrade_token(settings.detrade_ws_token) is not None
        or (
            hasattr(detrade_token_provider, '_db_token_getter')
            and detrade_token_provider._db_token_getter is not None
            and detrade_token_provider._usable_token(detrade_token_provider._db_token_getter()) is not None
        )
    )

    return {
        'status': 'ok',
        'app': settings.app_name,
        'env': settings.app_env,
        'topology': 'combined' if settings.run_background_jobs else 'web-plus-dedicated-worker',
        'product': {
            'game_market': settings.game_market,
            'supported_pairs': list(SUPPORTED_SPREAD_PAIRS.keys()),
            'product': settings.default_product,
            'default_duration_seconds': settings.default_expiry_seconds,
            'strategy_version': settings.strategy_version,
            'detrade_game_type': settings.detrade_game_type,
            'high_low_url': settings.bcgame_spread_url,
            'spread_url': settings.bcgame_spread_url,
        },
        'signal_mode': settings.signal_mode,
        'signals_enabled_default': settings.signals_enabled,
        'broadcasts_enabled_default': settings.broadcasts_enabled,
        'channel_broadcast_enabled': False,
        'telegram_configured': bool(settings.telegram_bot_token),
        'startup_ok': startup_check.ok,
        'startup_warnings': startup_check.warnings,
        'detrade_spread': {
            **detrade_observer.status_summary(),
            'authorization_configured': auth_configured,
        },
        'market_data': {
            'provider': market_data_service.provider.name,
            'connected': market_data_service.connected,
            'fresh': bool(snapshot and snapshot.fresh),
            'age_seconds': round(snapshot.age_seconds, 3) if snapshot else None,
            'error_code': 'market_feed_unavailable' if market_data_service.last_error else None,
            'candle_cache_ready': bool(candles),
            'candle_cache_age_seconds': await market_data_service.cache.get_candle_age_seconds(default_spec.binance_symbol),
            'candle_refresh_age_seconds': (
                round(candle_refresh_age, 3) if candle_refresh_age is not None else None
            ),
            'candle_cache_error_code': 'candle_cache_unavailable' if market_data_service.candle_last_error else None,
            'recent_trade_count': recent_trade_count,
            'recent_trade_span_seconds': round(recent_trade_span, 3),
            'pairs': binance_pairs_status,
        },
        'composite_order_books': composite_orderbook_service.status_summary(),
        'prediction_engine': signal_intelligence_service.operational_status(),
        'dedicated_worker': _worker_heartbeat_status() if not settings.run_background_jobs else None,
        'background_jobs': {
            'local_to_web': settings.run_background_jobs,
            'leader': background_job_coordinator.is_leader if settings.run_background_jobs else False,
            'coordinator_error_code': 'coordinator_error' if (settings.run_background_jobs and background_job_coordinator.last_error) else None,
            'signal_worker_error_code': 'signal_worker_error' if (settings.run_background_jobs and signal_lifecycle_worker.last_error) else None,
            'broadcast_worker_error_code': 'broadcast_worker_error' if (settings.run_background_jobs and broadcast_worker.last_error) else None,
            'verification_worker_error_code': 'verification_worker_error' if (settings.run_background_jobs and verification_delivery_worker.last_error) else None,
            'cleanup_error_code': 'cleanup_error' if (settings.run_background_jobs and retention_cleanup_service.last_error) else None,
            'cleanup_last_run_at': retention_cleanup_service.last_run_at if settings.run_background_jobs else None,
            'cleanup_last_deleted': cleanup_result.total if (settings.run_background_jobs and cleanup_result) else None,
        },
    }


@app.get('/ready')
def ready():
    if not startup_check.ok:
        raise HTTPException(status_code=503, detail={'errors': startup_check.errors})
    try:
        with engine.connect() as connection:
            connection.execute(text('SELECT 1'))
    except Exception as exc:
        raise HTTPException(status_code=503, detail='database_unavailable') from exc
    return {'status': 'ready'}


@app.get('/market/status')
async def market_status():
    default_spec = get_pair_spec(settings.game_market)
    snapshot = await market_data_service.cache.get_snapshot(
        default_spec.binance_symbol,
        settings.market_data_max_age_seconds,
    )
    if snapshot is None:
        raise HTTPException(status_code=503, detail='market_data_unavailable')
    return {
        'game_market': settings.game_market,
        'analysis_symbol': snapshot.symbol,
        'price': snapshot.price,
        'event_time': snapshot.event_time,
        'provider': snapshot.provider,
        'age_seconds': round(snapshot.age_seconds, 3),
        'fresh': snapshot.fresh,
    }


_STATIC_LANDER_INDEX = Path(__file__).resolve().parent.parent / 'static_lander' / 'index.html'


@app.get('/')
@app.get('/lander.html')
@app.get('/bridge.html')
async def lander_page():
    if _STATIC_LANDER_INDEX.is_file():
        html = _STATIC_LANDER_INDEX.read_text(encoding='utf-8')
        bot_user = json.dumps(settings.telegram_bot_username or 'ai_bcgame_win_bot')
        pixel_id = json.dumps(settings.meta_pixel_id or None)
        inject = f'<script>window.TELEGRAM_BOT_USERNAME={bot_user};window.DEFAULT_PIXEL_ID={pixel_id};</script>'
        html = html.replace('<head>', f'<head>\n  {inject}', 1)
        return HTMLResponse(content=html)
    return RedirectResponse(url='/lander')


@app.get('/bridge')
@app.get('/lander')
async def bridge_redirect(fbclid: str | None = None, bot: str | None = None):
    bot_username = bot or settings.telegram_bot_username or 'ai_bcgame_win_bot'
    if fbclid and fbclid.strip():
        target = f'https://t.me/{bot_username}?start=fbclid_{fbclid.strip()}'
    else:
        target = f'https://t.me/{bot_username}?start=welcome'
    return RedirectResponse(url=target, status_code=307)


@app.post('/telegram/webhook')
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if telegram_app is None:
        raise HTTPException(status_code=503, detail='telegram_not_configured')
    if not settings.telegram_webhook_secret:
        raise HTTPException(status_code=503, detail='telegram_webhook_secret_not_configured')
    if (
        not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(x_telegram_bot_api_secret_token, settings.telegram_webhook_secret)
    ):
        raise HTTPException(status_code=403, detail='invalid_webhook_secret')

    content_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if content_type != 'application/json':
        raise HTTPException(status_code=415, detail='application_json_required')

    content_length = request.headers.get('content-length')
    if content_length:
        try:
            if int(content_length) > settings.telegram_webhook_max_body_bytes:
                raise HTTPException(status_code=413, detail='webhook_body_too_large')
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='invalid_content_length') from exc

    body = await request.body()
    if len(body) > settings.telegram_webhook_max_body_bytes:
        raise HTTPException(status_code=413, detail='webhook_body_too_large')

    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail='invalid_json') from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='invalid_update')

    update_id = payload.get('update_id')
    if not isinstance(update_id, int):
        raise HTTPException(status_code=400, detail='invalid_update_id')

    user_id = telegram_update_user_id(payload)
    if not await webhook_backpressure.allow_user(user_id):
        raise HTTPException(status_code=429, detail='user_update_rate_limited')
    if not await webhook_backpressure.acquire():
        raise HTTPException(status_code=429, detail='webhook_capacity_busy')

    try:
        with SessionLocal() as db:
            claim = WebhookReceiptService(db).claim(update_id)
            if claim.duplicate:
                return {'ok': True, 'duplicate': True}
            if not claim.claimed:
                raise HTTPException(status_code=503, detail='update_already_processing')

        try:
            update = Update.de_json(payload, telegram_app.bot)
            await asyncio.wait_for(
                telegram_app.process_update(update),
                timeout=settings.telegram_update_processing_timeout_seconds,
            )
        except TimeoutError as exc:
            with SessionLocal() as db:
                WebhookReceiptService(db).fail(update_id, 'TimeoutError')
            raise HTTPException(status_code=503, detail='update_processing_timeout') from exc
        except Exception as exc:
            with SessionLocal() as db:
                WebhookReceiptService(db).fail(update_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail='update_processing_failed') from exc

        with SessionLocal() as db:
            WebhookReceiptService(db).succeed(update_id)
        return {'ok': True}
    finally:
        webhook_backpressure.release()
