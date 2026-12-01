from app.core.config import Settings
from app.core.startup import validate_settings


def production(**overrides) -> Settings:
    base = dict(
        app_env='production',
        database_url='postgresql+psycopg://user:pass@localhost:5432/bcgame',
        telegram_bot_token='123456:ABCDEF',
        telegram_webhook_secret='bcgame_secret_1234567890',
        owner_telegram_id=7994329706,
        bcgame_registration_url='https://bc.game/i-reg',
        bcgame_deposit_url='https://bc.game/wallet/deposit',
        bcgame_spread_url='https://bc.game/trading/spread',
        signal_mode='LIVE',
        signals_enabled=True,
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


def test_safe_defaults_are_valid_for_high_low_spread():
    settings = Settings(_env_file=None)
    result = validate_settings(settings)
    assert result.ok is True
    assert settings.signal_mode == 'PAPER'
    assert settings.signals_enabled is False
    assert settings.broadcasts_enabled is False
    assert settings.channel_broadcast_enabled is False
    assert settings.default_product == 'BC_HIGH_LOW_SPREAD'
    assert settings.default_expiry_seconds == 30
    assert settings.strategy_version == 'SPREAD_BREAKOUT_V1'
    assert settings.bcgame_spread_url == 'https://bc.game/trading/spread'
    assert settings.signal_user_cooldown_seconds == 0.0


def test_safe_production_configuration_passes():
    assert validate_settings(production()).ok is True


def test_spread_product_and_url_are_enforced_in_production():
    assert not validate_settings(production(default_product='BC_UPDOWN_5S')).ok
    assert not validate_settings(production(strategy_version='BTC_ORIGINAL_INTELLIGENCE_TIMER_V1')).ok
    assert not validate_settings(production(bcgame_spread_url='https://bc.game/trading/up-down')).ok
    assert not validate_settings(production(game_market='INVALID/USD')).ok
    assert not validate_settings(production(spread_min_move_ratio=0.0)).ok
