from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.detrade_spread import SUPPORTED_SPREAD_PAIRS, normalize_game_market
from app.models.entities import Signal, SignalDirection, User, UserStatus
from app.services.admin_ops import AdminOpsService
from app.services.signal_intelligence import signal_intelligence_service
from app.services.signal_records import SignalRecordService

settings = get_settings()


@dataclass(frozen=True)
class UserSignalResult:
    signal: Signal | None
    available: bool
    reason: str


class UserSignalService:
    """User-facing High Low Spread scanner with per-user pair selection and unlimited concurrent trades."""

    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _cooldown_active(user: User, now: datetime) -> bool:
        if settings.signal_user_cooldown_seconds <= 0 or user.last_scan_requested_at is None:
            return False
        previous = user.last_scan_requested_at
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        return (now - previous).total_seconds() < settings.signal_user_cooldown_seconds

    def get_user_pair(self, user: User) -> str:
        return normalize_game_market(getattr(user, 'preferred_pair', None), default=settings.game_market)

    def set_user_pair(self, user: User, pair: str) -> str:
        cleaned = pair.strip().upper().replace('-', '/')
        if cleaned not in SUPPORTED_SPREAD_PAIRS:
            raise ValueError(f'Unsupported Spread pair: {pair}')
        user.preferred_pair = cleaned
        self.db.commit()
        self.db.refresh(user)
        return cleaned

    async def request_scan(
        self,
        user_id: int,
        pair_override: str | None = None,
        *,
        watch_seconds: float = 0.0,
    ) -> UserSignalResult:
        if settings.signal_mode.upper() != 'LIVE':
            return UserSignalResult(None, False, 'Signals are in PAPER validation mode and are not actionable.')

        user = self.db.scalar(select(User).where(User.id == user_id))
        if user is None or user.status != UserStatus.APPROVED or user.is_blocked:
            self.db.rollback()
            return UserSignalResult(None, False, 'Approved access is required.')

        enabled = AdminOpsService(self.db).get_bool(
            AdminOpsService.SIGNALS_ENABLED_KEY,
            default=settings.signals_enabled,
        )
        if not enabled:
            self.db.rollback()
            return UserSignalResult(None, False, 'Signals are currently disabled.')

        now = datetime.now(timezone.utc)
        if self._cooldown_active(user, now):
            self.db.rollback()
            return UserSignalResult(None, False, 'Please wait briefly before scanning again.')

        target_pair = (
            normalize_game_market(pair_override, default=self.get_user_pair(user))
            if pair_override
            else self.get_user_pair(user)
        )
        self.db.rollback()

        intelligence = await signal_intelligence_service.scan(target_pair)
        if (
            watch_seconds > 0.0
            and intelligence.service_available
            and intelligence.direction == SignalDirection.NO_TRADE
            and intelligence.quality != 'UNAVAILABLE'
        ):
            poll_s = max(0.30, float(settings.signal_watch_poll_seconds))
            deadline = time.monotonic() + min(15.0, float(watch_seconds))
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                await asyncio.sleep(min(poll_s, remaining))
                candidate = await signal_intelligence_service.scan(target_pair)
                if not candidate.service_available:
                    break
                intelligence = candidate
                if candidate.direction in {SignalDirection.UP, SignalDirection.DOWN} or candidate.quality == 'UNAVAILABLE':
                    break

        if not intelligence.service_available:
            return UserSignalResult(
                None,
                False,
                f'🔄 Live {target_pair} market data is syncing. Please tap Scan again in a moment.',
            )

        user = self.db.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None or user.status != UserStatus.APPROVED or user.is_blocked:
            self.db.rollback()
            return UserSignalResult(None, False, 'Approved access is required.')

        enabled = AdminOpsService(self.db).get_bool(
            AdminOpsService.SIGNALS_ENABLED_KEY,
            default=settings.signals_enabled,
        )
        if not enabled or settings.signal_mode.upper() != 'LIVE':
            self.db.rollback()
            return UserSignalResult(None, False, 'Signals are currently disabled.')

        now = datetime.now(timezone.utc)
        if self._cooldown_active(user, now):
            self.db.rollback()
            return UserSignalResult(None, False, 'Please wait briefly before scanning again.')

        user.last_scan_requested_at = now
        signal = SignalRecordService(self.db).record_scan(
            intelligence,
            requested_by_user_id=user_id,
        )
        return UserSignalResult(signal, True, intelligence.reason)
