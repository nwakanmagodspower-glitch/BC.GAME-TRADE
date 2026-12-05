from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    app_name: str = 'BCGAME TRADE'
    app_env: str = 'development'
    database_url: str = 'sqlite:///./bcgame_trade.db'
    run_background_jobs: bool = False

    telegram_bot_token: str | None = None
    telegram_webhook_secret: str | None = None
    owner_telegram_id: int | None = None
    telegram_channel_id: int | str | None = None
    telegram_channel_invite_link: str | None = None
    channel_broadcast_enabled: bool = False
    channel_broadcast_interval_seconds: int = 900
    telegram_webhook_max_body_bytes: int = 1_000_000
    telegram_update_processing_timeout_seconds: int = 60
    telegram_webhook_max_concurrency: int = 32
    telegram_webhook_queue_timeout_seconds: float = 0.25
    telegram_user_update_limit: int = 30
    telegram_user_update_window_seconds: float = 10.0

    bcgame_registration_url: str | None = None
    bcgame_registration_url_starter: str | None = None
    bcgame_registration_url_vip: str | None = None
    bcgame_deposit_url: str | None = None
    bcgame_spread_url: str = 'https://bc.game/trading'
    support_url: str | None = None
    welcome_video_file_id: str | None = None
    welcome_video_url: str | None = None

    signal_mode: str = 'PAPER'
    signals_enabled: bool = False
    broadcasts_enabled: bool = False

    game_market: str = 'BTC/USD'
    analysis_pair: str = 'BTCUSDT'
    default_pair: str = 'BTCUSDT'
    default_product: str = 'BC_HIGH_LOW'
    default_expiry_seconds: int = 30
    strategy_version: str = 'HIGH_LOW_V1'
    detrade_game_type: int = 1
    composite_feeds_enabled: bool = True
    high_low_min_payout_pct: float = 75.0

    detrade_ws_enabled: bool = False
    detrade_ws_url: str = 'wss://websocket.detrade.com/ws'
    detrade_ws_token: str | None = None
    detrade_auth_mode: str = 'QUERY'
    detrade_origin: str = 'https://bc.game'
    detrade_user_agent: str = 'Mozilla/5.0'
    detrade_device: str = 'web-pc'
    detrade_client_type: int = 1
    detrade_kline_history_url: str = 'https://api.detrade.com/api/data/kline/history/ticker/latest'
    detrade_stale_after_ms: int = 8000
    detrade_probe_timeout_seconds: float = 2.5
    detrade_ping_interval_seconds: float = 5.0
    detrade_ping_timeout_seconds: float = 10.0
    detrade_reconnect_seconds: float = 2.0
    detrade_reconnect_max_seconds: float = 30.0
    detrade_max_frame_bytes: int = 1_000_000

    # Classic High Low (Zero Spread) Multi-Exchange Order-Book & Exhaustion Reversal thresholds
    signal_min_score: int = 4
    signal_min_margin: int = 2
    spread_min_move_ratio: float = 1.20
    signal_watch_max_seconds: float = 18.0
    signal_watch_poll_seconds: float = 0.5
    display_timezone_offset_hours: int = 1
    display_timezone_label: str = 'WAT'
    signal_trade_flow_lookback_seconds: int = 15
    signal_settlement_window_seconds: int = 5
    signal_scan_coalesce_ms: int = 250
    signal_user_cooldown_seconds: float = 0.0
    session_discipline_win_threshold: int = 3
    session_discipline_cooldown_minutes: int = 0
    worker_heartbeat_max_age_seconds: int = 30

    market_data_provider: str = 'BINANCE_SPOT'
    market_data_rest_base_url: str = 'https://api.binance.com'
    market_data_ws_base_url: str = 'wss://stream.binance.com:9443/ws'
    market_data_max_age_seconds: int = 3
    market_data_reconnect_seconds: int = 3
    market_data_kline_limit: int = 120
    market_data_rest_max_response_bytes: int = 1_000_000
    market_candle_refresh_seconds: int = 15
    market_candle_max_age_seconds: int = 90
    market_data_future_skew_seconds: float = 2.0
    market_trade_buffer_size: int = 50_000

    verification_max_deposit_proofs: int = 3
    verification_max_photo_bytes: int = 10_000_000
    verification_min_evidence_interval_seconds: float = 0.5
    verification_delivery_max_attempts: int = 5

    temporary_retention_days: int = 3
    cleanup_interval_seconds: int = 21600

    # Meta Conversions API (CAPI) & Ad Attribution
    meta_pixel_id: str | None = None
    meta_capi_access_token: str | None = None
    meta_test_event_code: str | None = None
    telegram_bot_username: str = 'bcgame_trade_bot'
    bridge_url: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
