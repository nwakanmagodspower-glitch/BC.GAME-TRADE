from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.detrade_observer import detrade_observer
from app.integrations.detrade_spread import get_pair_spec, normalize_game_market
from app.models.entities import Signal, SignalDirection, SignalStatus
from app.services.market_data import market_data_service

settings = get_settings()


class SignalLifecycleService:
    """Internal Classic High Low (Zero Spread) & legacy Spread signal settlement bookkeeping."""

    def __init__(self, db: Session):
        self.db = db

    async def activate_if_due(self, signal: Signal, now: datetime | None = None) -> Signal:
        if signal.status != SignalStatus.WAITING_ENTRY or signal.direction not in {SignalDirection.UP, SignalDirection.DOWN}:
            return signal
        current = now or datetime.now(timezone.utc)
        entry_at = signal.entry_at or signal.created_at or current
        if entry_at.tzinfo is None:
            entry_at = entry_at.replace(tzinfo=timezone.utc)
        if current < entry_at:
            return signal

        pair = normalize_game_market(signal.market, default=settings.game_market)
        spec = get_pair_spec(pair)
        dt_snap = detrade_observer.get_index_snapshot(pair, max_age_seconds=6.0)
        if dt_snap and dt_snap.book_ticker:
            signal.reference_entry_price = dt_snap.book_ticker.mid_price
        else:
            ext = await market_data_service.cache.get_snapshot(spec.binance_symbol, settings.market_data_max_age_seconds)
            if ext and ext.fresh:
                signal.reference_entry_price = ext.price
            else:
                return self._expire(signal, 'Entry reference price was unavailable at activation.')

        signal.status = SignalStatus.ACTIVE
        self.db.commit()
        self.db.refresh(signal)
        return signal

    async def settle_if_due(self, signal: Signal, now: datetime | None = None) -> Signal:
        if signal.status != SignalStatus.ACTIVE or signal.direction not in {SignalDirection.UP, SignalDirection.DOWN}:
            return signal
        if signal.reference_entry_price is None or signal.expiry_at is None:
            return self._expire(signal, 'Active signal is missing entry reference or expiry timestamp.')

        current = now or datetime.now(timezone.utc)
        expiry_at = signal.expiry_at if signal.expiry_at.tzinfo else signal.expiry_at.replace(tzinfo=timezone.utc)
        if current < expiry_at:
            return signal

        deadline = expiry_at + timedelta(seconds=max(2, settings.signal_settlement_window_seconds))
        pair = normalize_game_market(signal.market, default=settings.game_market)
        spec = get_pair_spec(pair)

        # Check authoritative DeTrade Composite Index first (actual Spread settlement index)
        dt_snap = detrade_observer.get_index_snapshot(pair, max_age_seconds=6.0)
        if dt_snap and dt_snap.book_ticker and dt_snap.book_ticker.event_time >= expiry_at and current <= deadline:
            # Prefer the earliest DeTrade 500ms tick at/after expiry_at for exact settlement alignment
            expiry_tick = next(
                (t for t in (getattr(dt_snap, 'recent_ticks', None) or ()) if t.event_time >= expiry_at and t.event_time <= deadline),
                None,
            )
            close_price = expiry_tick.price if expiry_tick is not None else dt_snap.book_ticker.mid_price
            signal.reference_expiry_price = close_price
            spread = float(signal.spread_value or 0.0)
            entry = float(signal.reference_entry_price)
            if spread > 0:
                if signal.direction == SignalDirection.UP:
                    won = close_price >= round(entry + spread, 12)
                else:
                    won = close_price <= round(entry - spread, 12)
                signal.status = SignalStatus.WIN if won else SignalStatus.LOSS
                signal.status_reason = (
                    f'Settled against DeTrade Composite Index ({close_price:g} vs entry {entry:g} ± {spread:g}).'
                )
            else:
                # Classic High Low (type=1, single-price zero spread settlement)
                if close_price == entry:
                    signal.status = SignalStatus.TIE
                elif signal.direction == SignalDirection.UP:
                    signal.status = SignalStatus.WIN if close_price > entry else SignalStatus.LOSS
                else:
                    signal.status = SignalStatus.WIN if close_price < entry else SignalStatus.LOSS
                signal.status_reason = (
                    f'Settled zero-spread against DeTrade Composite Index ({close_price:g} vs entry {entry:g}).'
                )
            data = dict(signal.features_snapshot or {})
            m_meta = dict(data.get('_market') or {})
            m_meta['settled_at'] = current.isoformat()
            m_meta['settlement_provider'] = 'DETRADE_INDEX'
            data['_market'] = m_meta
            signal.features_snapshot = data
            self.db.commit()
            self.db.refresh(signal)
            return signal

        # Wait out the full settlement window before giving up on DeTrade's 500ms close tick
        if current <= deadline:
            return signal

        # Settlement window elapsed without confirmed DeTrade close: capture external Binance
        # sample strictly for diagnostics, never to claim WIN or LOSS.
        ext = await market_data_service.cache.get_snapshot(spec.binance_symbol, settings.market_data_max_age_seconds)
        if ext and ext.fresh and ext.event_time >= expiry_at:
            signal.reference_expiry_price = ext.price
            data = dict(signal.features_snapshot or {})
            m_meta = dict(data.get('_market') or {})
            m_meta['settled_at'] = current.isoformat()
            m_meta['external_expiry_provider'] = ext.provider
            data['_market'] = m_meta
            signal.features_snapshot = data
            self.db.commit()
            self.db.refresh(signal)
            return self._expire(
                signal,
                'Authoritative DeTrade High Low close price was not confirmed; no WIN or LOSS was guessed from external feed.',
            )

        return self._expire(signal, 'High Low settlement window elapsed without confirmed DeTrade index close.')

    def _expire(self, signal: Signal, reason: str) -> Signal:
        signal.status = SignalStatus.EXPIRED
        signal.status_reason = reason
        data = dict(signal.features_snapshot or {})
        data['_expired_at'] = datetime.now(timezone.utc).isoformat()
        signal.features_snapshot = data
        self.db.commit()
        self.db.refresh(signal)
        return signal
