from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.detrade_spread import SUPPORTED_SPREAD_PAIRS, normalize_game_market
from app.models.entities import Signal, SignalDirection, User, UserStatus
from app.services.admin_ops import AdminOpsService
from app.services.signal_intelligence import IntelligenceResult, signal_intelligence_service
from app.services.signal_records import SignalRecordService

settings = get_settings()

_NON_WATCHABLE_QUALITIES = frozenset({'UNAVAILABLE', 'MARKET_CLOSED', 'PAYOUT_TOO_LOW'})


@dataclass(frozen=True)
class UserSignalResult:
    signal: Signal | None
    available: bool
    reason: str
    was_armed: bool = False


class UserSignalService:
    """User-facing Classic High Low (Zero Spread) scanner with Two-Stage pre-alert watch & pair locking."""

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
            raise ValueError(f'Unsupported High Low pair: {pair}')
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
        on_armed: Callable[[IntelligenceResult, float], Awaitable[None]] | None = None,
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

        async def _scan_pair(include_hot: bool) -> IntelligenceResult:
            if include_hot:
                return await signal_intelligence_service.scan(target_pair)
            try:
                return await signal_intelligence_service.scan(target_pair, include_hot_pairs=False)
            except TypeError:
                return await signal_intelligence_service.scan(target_pair)

        will_watch = watch_seconds > 0.0
        intelligence = await _scan_pair(include_hot=not will_watch)
        was_armed = False
        last_armed_key: tuple[str | None, int | None] | None = None
        last_armed_at: float = 0.0
        grace_extended = False

        if (
            will_watch
            and intelligence.service_available
            and intelligence.direction == SignalDirection.NO_TRADE
            and intelligence.quality not in _NON_WATCHABLE_QUALITIES
        ):
            poll_s = max(0.30, float(settings.signal_watch_poll_seconds))
            capped_watch = min(25.0, float(watch_seconds))
            started_mono = time.monotonic()
            deadline = started_mono + capped_watch
            hard_max_deadline = started_mono + min(25.0, capped_watch + 4.0)
            min_arm_rem = 2.5 if capped_watch >= 5.0 else 0.0

            async def _maybe_notify_armed(cand: IntelligenceResult, rem_s: float) -> None:
                nonlocal was_armed, last_armed_key, last_armed_at, deadline, grace_extended
                dec = cand.decision
                if dec is None or not getattr(dec, 'armed_direction', None):
                    return
                if rem_s < min_arm_rem:
                    return
                now_m = time.monotonic()
                key = (dec.armed_direction, dec.armed_delay_seconds)
                if key == last_armed_key:
                    return
                # Prevent rapid UP <-> DOWN pre-alert flip-flops while trader is hovering
                if last_armed_key is not None and (now_m - last_armed_at) < 2.5:
                    return
                # Grant one brief +4s confirmation grace if a setup arms near the end of the watch window
                if not grace_extended and capped_watch >= 5.0 and rem_s < 5.0 and hard_max_deadline > deadline:
                    deadline = hard_max_deadline
                    grace_extended = True
                    rem_s = max(rem_s, deadline - now_m)
                was_armed = True
                last_armed_key = key
                last_armed_at = now_m
                if on_armed is not None:
                    try:
                        await on_armed(cand, rem_s)
                    except Exception:
                        pass

            await _maybe_notify_armed(intelligence, capped_watch)
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                await asyncio.sleep(min(poll_s, remaining))
                candidate = await _scan_pair(include_hot=False)
                if not candidate.service_available:
                    break
                intelligence = candidate
                if (
                    candidate.direction in {SignalDirection.UP, SignalDirection.DOWN}
                    or candidate.quality in _NON_WATCHABLE_QUALITIES
                ):
                    break
                await _maybe_notify_armed(candidate, max(0.0, deadline - time.monotonic()))

            if (
                intelligence.service_available
                and intelligence.direction == SignalDirection.NO_TRADE
                and intelligence.quality not in _NON_WATCHABLE_QUALITIES
                and hasattr(signal_intelligence_service, 'populate_hot_pairs')
            ):
                try:
                    intelligence = await signal_intelligence_service.populate_hot_pairs(intelligence)
                except Exception:
                    pass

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
        return UserSignalResult(signal, True, intelligence.reason, was_armed=was_armed)
