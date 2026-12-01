from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.detrade_spread import SUPPORTED_SPREAD_PAIRS, normalize_game_market
from app.models.entities import Signal, SignalDirection, SignalStatus, utcnow
from app.services.signal_intelligence import IntelligenceResult

settings = get_settings()


class SignalRecordService:
    def __init__(self, db: Session):
        self.db = db

    def record_scan(
        self,
        result: IntelligenceResult,
        requested_by_user_id: int | None = None,
    ) -> Signal:
        if not result.service_available:
            raise ValueError('Unavailable market/service states cannot be persisted as strategy signals.')
        game_market = normalize_game_market(result.game_market, default='')
        if game_market not in SUPPORTED_SPREAD_PAIRS:
            raise ValueError(f'Unsupported High/Low Spread market cannot be persisted: {result.game_market}')

        is_trade = result.direction in {SignalDirection.UP, SignalDirection.DOWN}
        status = SignalStatus.ACTIVE if is_trade else SignalStatus.NO_TRADE

        recorded_at = utcnow()
        delay_s = result.delay_seconds or settings.default_expiry_seconds
        entry_win_s = (
            int(result.decision.entry_window_seconds)
            if result.decision is not None and getattr(result.decision, 'entry_window_seconds', None)
            else (2 if delay_s <= 15 else 4)
        )
        expiry_at = (recorded_at + timedelta(seconds=delay_s)) if is_trade else None
        entry_window_end = (recorded_at + timedelta(seconds=entry_win_s)) if is_trade else None

        feature_data = result.features.to_dict() if result.features is not None else {}
        if result.decision is not None:
            feature_data['_decision'] = result.decision.to_dict()
        if result.engine_details is not None:
            feature_data['_engine'] = result.engine_details

        feature_data['_spread'] = {
            'game_market': game_market,
            'delay_seconds': delay_s,
            'spread_value': result.spread_value,
            'payout_pct': result.payout_pct,
            'entry_price': result.reference_price,
            'target_price': result.target_price,
        }
        feature_data['_market'] = {
            'game_market': game_market,
            'analysis_pair': result.market,
            'scan_price': result.reference_price,
            'provider': result.market_snapshot.provider if result.market_snapshot else None,
            'event_time': result.market_snapshot.event_time.isoformat() if result.market_snapshot else None,
            'activated_at': recorded_at.isoformat() if is_trade else None,
        }

        conf = float(result.decision.confidence_pct) if result.decision is not None else None

        signal = Signal(
            requested_by_user_id=requested_by_user_id,
            bcgame_round_id=None,
            market=game_market,
            product=settings.default_product,
            direction=result.direction,
            status=status,
            strategy_version=settings.strategy_version,
            confidence=conf,
            delay_seconds=delay_s if is_trade else result.delay_seconds,
            spread_value=result.spread_value,
            payout_pct=result.payout_pct,
            target_price=result.target_price,
            created_at=recorded_at,
            entry_at=recorded_at if is_trade else None,
            entry_window_start=recorded_at if is_trade else None,
            entry_window_end=entry_window_end,
            expiry_at=expiry_at,
            reference_entry_price=result.reference_price if is_trade else None,
            features_snapshot=feature_data,
            decision_reason=result.reason,
        )
        self.db.add(signal)
        self.db.commit()
        self.db.refresh(signal)
        return signal
