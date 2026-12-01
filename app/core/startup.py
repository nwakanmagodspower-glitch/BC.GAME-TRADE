from dataclasses import dataclass
from urllib.parse import urlparse

from app.core.config import Settings
from app.integrations.detrade_spread import SUPPORTED_SPREAD_PAIRS
from app.integrations.detrade_token_provider import usable_detrade_token


@dataclass(frozen=True)
class StartupCheck:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


def _valid_https_url(value: str | None) -> bool:
    if not value:
        return False
    parsed = urlparse(value)
    return (
        parsed.scheme == 'https'
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def _valid_provider_url(value: str, schemes: set[str]) -> bool:
    parsed = urlparse(value)
    return (
        parsed.scheme in schemes
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def validate_settings(settings: Settings) -> StartupCheck:
    errors: list[str] = []
    warnings: list[str] = []
    mode = settings.signal_mode.upper()

    if mode not in {'PAPER', 'LIVE'}:
        errors.append('SIGNAL_MODE must be PAPER or LIVE')

    if settings.game_market.upper() not in SUPPORTED_SPREAD_PAIRS:
        errors.append(f'GAME_MARKET must be one of {sorted(SUPPORTED_SPREAD_PAIRS.keys())}')
    if settings.default_product.upper() != 'BC_HIGH_LOW_SPREAD':
        errors.append('DEFAULT_PRODUCT must be BC_HIGH_LOW_SPREAD')
    if settings.default_expiry_seconds not in {15, 30, 60}:
        errors.append('DEFAULT_EXPIRY_SECONDS must be 15, 30, or 60 for High Low Spread')
    if settings.strategy_version != 'SPREAD_BREAKOUT_V1':
        errors.append('STRATEGY_VERSION must be SPREAD_BREAKOUT_V1')
    if not (2 <= settings.signal_min_score <= 10) or not (1 <= settings.signal_min_margin <= 10):
        errors.append('SIGNAL_MIN_SCORE must be between 2 and 10 and SIGNAL_MIN_MARGIN between 1 and 10')
    if settings.spread_min_move_ratio <= 0:
        errors.append('SPREAD_MIN_MOVE_RATIO must be greater than zero')

    if settings.market_data_max_age_seconds <= 0:
        errors.append('MARKET_DATA_MAX_AGE_SECONDS must be greater than zero')
    if settings.market_candle_refresh_seconds <= 0:
        errors.append('MARKET_CANDLE_REFRESH_SECONDS must be greater than zero')
    if settings.market_candle_max_age_seconds < settings.market_candle_refresh_seconds:
        errors.append('MARKET_CANDLE_MAX_AGE_SECONDS must not be shorter than MARKET_CANDLE_REFRESH_SECONDS')
    if settings.market_data_future_skew_seconds < 0:
        errors.append('MARKET_DATA_FUTURE_SKEW_SECONDS cannot be negative')
    if not _valid_provider_url(settings.market_data_rest_base_url, {'https'}):
        errors.append('MARKET_DATA_REST_BASE_URL must be HTTPS without embedded credentials')
    if not _valid_provider_url(settings.market_data_ws_base_url, {'wss'}):
        errors.append('MARKET_DATA_WS_BASE_URL must be WSS without embedded credentials')
    if settings.market_data_provider.upper() == 'BINANCE_SPOT':
        if urlparse(settings.market_data_rest_base_url).hostname != 'api.binance.com':
            errors.append('BINANCE_SPOT REST origin must be api.binance.com')
        if urlparse(settings.market_data_ws_base_url).hostname != 'stream.binance.com':
            errors.append('BINANCE_SPOT WebSocket origin must be stream.binance.com')
    if not 55 <= settings.market_data_kline_limit <= 1000:
        errors.append('MARKET_DATA_KLINE_LIMIT must be between 55 and 1000')
    if settings.market_data_rest_max_response_bytes < 16_384:
        errors.append('MARKET_DATA_REST_MAX_RESPONSE_BYTES is too small')

    if settings.signal_scan_coalesce_ms < 0:
        errors.append('SIGNAL_SCAN_COALESCE_MS cannot be negative')
    if settings.signal_user_cooldown_seconds < 0:
        errors.append('SIGNAL_USER_COOLDOWN_SECONDS cannot be negative')
    if settings.signal_settlement_window_seconds <= 0:
        errors.append('SIGNAL_SETTLEMENT_WINDOW_SECONDS must be greater than zero')
    if settings.signal_trade_flow_lookback_seconds <= 0:
        errors.append('SIGNAL_TRADE_FLOW_LOOKBACK_SECONDS must be greater than zero')
    if settings.worker_heartbeat_max_age_seconds <= 0:
        errors.append('WORKER_HEARTBEAT_MAX_AGE_SECONDS must be greater than zero')

    if settings.temporary_retention_days <= 0:
        errors.append('TEMPORARY_RETENTION_DAYS must be greater than zero')
    if settings.cleanup_interval_seconds <= 0:
        errors.append('CLEANUP_INTERVAL_SECONDS must be greater than zero')

    if settings.telegram_webhook_max_body_bytes < 1024:
        errors.append('TELEGRAM_WEBHOOK_MAX_BODY_BYTES is too small')
    if settings.telegram_update_processing_timeout_seconds <= 0:
        errors.append('TELEGRAM_UPDATE_PROCESSING_TIMEOUT_SECONDS must be greater than zero')
    if settings.telegram_webhook_max_concurrency < 1:
        errors.append('TELEGRAM_WEBHOOK_MAX_CONCURRENCY must be at least 1')
    if settings.telegram_webhook_queue_timeout_seconds < 0:
        errors.append('TELEGRAM_WEBHOOK_QUEUE_TIMEOUT_SECONDS cannot be negative')
    if settings.telegram_user_update_limit < 1:
        errors.append('TELEGRAM_USER_UPDATE_LIMIT must be at least 1')
    if settings.telegram_user_update_window_seconds <= 0:
        errors.append('TELEGRAM_USER_UPDATE_WINDOW_SECONDS must be greater than zero')

    if settings.verification_max_deposit_proofs < 1:
        errors.append('VERIFICATION_MAX_DEPOSIT_PROOFS must be at least 1')
    if settings.verification_max_photo_bytes < 1024:
        errors.append('VERIFICATION_MAX_PHOTO_BYTES is too small')
    if settings.verification_min_evidence_interval_seconds < 0:
        errors.append('VERIFICATION_MIN_EVIDENCE_INTERVAL_SECONDS cannot be negative')
    if settings.verification_delivery_max_attempts < 1:
        errors.append('VERIFICATION_DELIVERY_MAX_ATTEMPTS must be at least 1')

    if settings.detrade_ws_enabled:
        if not _valid_provider_url(settings.detrade_ws_url, {'wss'}):
            errors.append('DETRADE_WS_URL must be WSS without embedded credentials')
        elif urlparse(settings.detrade_ws_url).hostname != 'websocket.detrade.com':
            errors.append('DETRADE_WS_URL must target websocket.detrade.com')
        if settings.detrade_auth_mode.upper() != 'QUERY':
            warnings.append('DeTrade WebSocket uses QUERY authentication.')
        if usable_detrade_token(settings.detrade_ws_token) is None:
            warnings.append('DeTrade token is not set in env; runtime DB token (/set_token) or public composite index + Binance feeds will be used.')
        if settings.detrade_stale_after_ms <= 0:
            errors.append('DETRADE_STALE_AFTER_MS must be greater than zero')
        if settings.detrade_probe_timeout_seconds <= 0:
            errors.append('DETRADE_PROBE_TIMEOUT_SECONDS must be greater than zero')
        if settings.detrade_ping_interval_seconds <= 0 or settings.detrade_ping_timeout_seconds <= 0:
            errors.append('DeTrade heartbeat settings must be greater than zero')
        if settings.detrade_reconnect_seconds <= 0 or settings.detrade_reconnect_max_seconds < settings.detrade_reconnect_seconds:
            errors.append('DeTrade reconnect settings are invalid')
        if settings.detrade_max_frame_bytes < 16_384:
            errors.append('DETRADE_MAX_FRAME_BYTES is too small')

    if settings.signals_enabled and mode != 'LIVE':
        errors.append('SIGNALS_ENABLED=true requires SIGNAL_MODE=LIVE')
    if settings.broadcasts_enabled and not settings.telegram_bot_token:
        errors.append('BROADCASTS_ENABLED=true requires TELEGRAM_BOT_TOKEN')

    if settings.app_env.lower() == 'production':
        if settings.database_url.startswith('sqlite'):
            errors.append('Production must use PostgreSQL, not SQLite')
        if not settings.telegram_bot_token:
            errors.append('Production requires TELEGRAM_BOT_TOKEN')
        if not settings.telegram_webhook_secret:
            errors.append('Production requires TELEGRAM_WEBHOOK_SECRET')
        if not settings.owner_telegram_id:
            errors.append('Production requires OWNER_TELEGRAM_ID')
        has_reg_url = bool(
            _valid_https_url(settings.bcgame_registration_url)
            or (
                _valid_https_url(settings.bcgame_registration_url_starter)
                and _valid_https_url(settings.bcgame_registration_url_vip)
            )
        )
        if not has_reg_url:
            errors.append('Production requires valid HTTPS BCGAME_REGISTRATION_URL (or both STARTER and VIP URLs)')
        if settings.bcgame_deposit_url and not _valid_https_url(settings.bcgame_deposit_url):
            errors.append('BCGAME_DEPOSIT_URL must be a valid HTTPS URL when provided')
        if not _valid_https_url(settings.bcgame_spread_url):
            errors.append('Production requires a valid HTTPS BCGAME_SPREAD_URL')
        elif urlparse(settings.bcgame_spread_url).hostname != 'bc.game' or urlparse(settings.bcgame_spread_url).path.rstrip('/') != '/trading/spread':
            errors.append('BCGAME_SPREAD_URL must target https://bc.game/trading/spread')
        if settings.support_url and not _valid_https_url(settings.support_url):
            errors.append('SUPPORT_URL must be a valid HTTPS URL when provided')
        if len(settings.telegram_webhook_secret or '') < 16:
            errors.append('TELEGRAM_WEBHOOK_SECRET must be at least 16 characters')

    return StartupCheck(ok=not errors, errors=tuple(errors), warnings=tuple(warnings))
