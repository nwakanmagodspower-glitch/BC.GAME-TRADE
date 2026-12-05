from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import get_settings
from app.integrations.bcgame import bcgame_adapter
from app.integrations.detrade_spread import (
    SUPPORTED_SPREAD_PAIRS,
    format_duration_label,
    format_price,
    normalize_game_market,
    spread_odds_registry,
)
from app.models.entities import Signal, SignalDirection, SignalStatus

settings = get_settings()


def _live_pair_badge(pair_key: str, fallback: str = '') -> str:
    min_pay = float(getattr(settings, 'high_low_min_payout_pct', 75.0))
    if not spread_odds_registry.is_pair_online(pair_key):
        return 'CLOSED'
    opts = spread_odds_registry.get_options_for_pair(pair_key)
    active = [
        o for o in opts
        if max(o.high_odds_pct, o.low_odds_pct) >= min_pay
        and not (o.delay_seconds == 60 and max(o.high_odds_pct, o.low_odds_pct) < 80.0)
    ]
    if active:
        return ' • '.join(f'{format_duration_label(o.delay_seconds)} (+{o.high_odds_pct:.0f}%)' for o in active)
    if opts:
        top = max(opts, key=lambda o: max(o.high_odds_pct, o.low_odds_pct))
        return f'Low payout (+{top.high_odds_pct:.0f}%)'
    return fallback


def build_scan_prompt_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if bcgame_adapter.spread_url:
        rows.append([InlineKeyboardButton('🚀 Open BC.GAME High Low', url=bcgame_adapter.spread_url)])
    rows.append([
        InlineKeyboardButton('⚡ Scan High Low', callback_data='menu:scan_now'),
        InlineKeyboardButton('🪙 Switch Pair', callback_data='menu:pairs'),
    ])
    return InlineKeyboardMarkup(rows)


def build_signal_keyboard(
    direction: SignalDirection,
    signal_id: int | None = None,
    hot_pairs: list[str] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if settings.signal_mode.upper() == 'LIVE' and direction in {SignalDirection.UP, SignalDirection.DOWN} and bcgame_adapter.spread_url:
        rows.append([InlineKeyboardButton('🚀 Open BC.GAME High Low', url=bcgame_adapter.spread_url)])
    elif direction == SignalDirection.NO_TRADE and hot_pairs:
        hot_buttons = [
            InlineKeyboardButton(f'🔥 Switch & Scan {p}', callback_data=f'pair:scan:{p}')
            for p in hot_pairs[:2]
            if p in SUPPORTED_SPREAD_PAIRS
        ]
        if hot_buttons:
            rows.append(hot_buttons)
    rows.append([
        InlineKeyboardButton('⚡ Scan Again', callback_data='menu:scan_now'),
        InlineKeyboardButton('🪙 Switch Pair', callback_data='menu:pairs'),
    ])
    return InlineKeyboardMarkup(rows)


def build_pair_selector_keyboard(current_pair: str | None = None) -> InlineKeyboardMarkup:
    active = normalize_game_market(current_pair, default=settings.game_market)
    rows: list[list[InlineKeyboardButton]] = []
    for pair_key, spec in SUPPORTED_SPREAD_PAIRS.items():
        prefix = '✅ ' if pair_key == active else '🪙 '
        badge = _live_pair_badge(pair_key, spec.badge)
        suffix = f' • {badge}' if badge else ''
        rows.append([
            InlineKeyboardButton(
                f'{prefix}{spec.display_name}{suffix}',
                callback_data=f'pair:select:{pair_key}',
            )
        ])
    if bcgame_adapter.spread_url:
        rows.append([InlineKeyboardButton('🚀 Open BC.GAME High Low', url=bcgame_adapter.spread_url)])
    rows.append([InlineKeyboardButton(f'⚡ Scan {active} Now', callback_data='menu:scan_now')])
    return InlineKeyboardMarkup(rows)


def format_scan_context(current_pair: str | None = None) -> str:
    pair = normalize_game_market(current_pair, default=settings.game_market)
    return (
        f'⚡ BC.GAME HIGH LOW — {pair}\n\n'
        '1️⃣ Open High Low on BC.GAME (bc.game/trading).\n'
        '2️⃣ Tap ⚡ Scan High Low and wait for 👀 GET READY.\n'
        '3️⃣ Pick the timer shown and tap UP or DOWN.'
    )


def format_armed_prealert(intelligence: Any, remaining_seconds: float) -> str:
    """Short Stage-1 'GET READY' pre-alert shown while waiting for entry confirmation."""
    dec = getattr(intelligence, 'decision', None)
    pair = normalize_game_market(getattr(intelligence, 'game_market', None), default=settings.game_market)
    lean = (getattr(dec, 'armed_direction', None) or 'UP').upper()
    icon = '🟢' if lean == 'UP' else '🔴'
    sec = getattr(dec, 'armed_delay_seconds', None) or 30
    dur_lbl = format_duration_label(int(sec))
    pay = getattr(dec, 'armed_payout_pct', None)
    pay_str = f' (+{float(pay):.0f}%)' if pay else ''
    rem = max(1, int(round(remaining_seconds)))
    return (
        f'👀 GET READY — {pair}\n\n'
        f'⏳ Possible: {icon} {lean}  •  {dur_lbl}{pay_str}\n'
        f'👉 Open {dur_lbl} on BC.GAME & stay ready (~{rem}s)…'
    )


def format_signal(signal: Signal, *, was_armed: bool = False) -> str:
    mode = settings.signal_mode.upper()
    paper = '\n\n🧪 PAPER VALIDATION — recorded only, do not trade.' if mode == 'PAPER' else ''
    data = signal.features_snapshot or {}
    decision = data.get('_decision') or {}
    spread_meta = data.get('_spread') or {}
    engine_meta = data.get('_engine') or {}

    pair = normalize_game_market(
        signal.market or spread_meta.get('game_market'),
        default=settings.game_market,
    )
    delay_s = int(
        signal.delay_seconds
        or decision.get('delay_seconds')
        or spread_meta.get('delay_seconds')
        or settings.default_expiry_seconds
    )
    dur_lbl = format_duration_label(delay_s)
    payout_pct = (
        signal.payout_pct
        if signal.payout_pct is not None
        else (decision.get('payout_pct') or spread_meta.get('payout_pct') or 85.0)
    )
    entry_price = (
        signal.reference_entry_price
        if signal.reference_entry_price is not None
        else (decision.get('entry_price') or spread_meta.get('entry_price'))
    )

    reason_str = signal.status_reason or signal.decision_reason or decision.get('reason', '')
    quality = str(decision.get('quality') or '')

    if signal.direction == SignalDirection.NO_TRADE or signal.status == SignalStatus.NO_TRADE:
        if quality == 'MARKET_CLOSED':
            return (
                f'🔒 {pair} — MARKET CLOSED\n\n'
                f'🕒 {reason_str}'
                + paper
            )

        if quality == 'PAYOUT_TOO_LOW':
            return (
                f'⚠️ {pair} — NO TRADE (Low Payout)\n\n'
                f'💰 {reason_str}\n'
                'Tap 🪙 Switch Pair or try again shortly.'
                + paper
            )

        hot_pairs = [str(p) for p in (engine_meta.get('hot_pairs') or []) if p in SUPPORTED_SPREAD_PAIRS]
        hot_line = f'\n🔥 Active now: {", ".join(hot_pairs)} — tap below to scan!' if hot_pairs else ''

        if quality == 'EXTREME_VOL':
            return (
                f'⏸️ {pair} — NO TRADE\n\n'
                'Extreme volatility right now — waiting for market to stabilize.'
                + hot_line
                + paper
            )

        if quality == 'DEAD_FLAT':
            return (
                f'⏸️ {pair} — NO TRADE\n\n'
                'Price is flat right now. Tap Scan Again in ~15s.'
                + hot_line
                + paper
            )

        if quality in {'LOW_EDGE', 'SPREAD_TOO_WIDE'}:
            return (
                f'⏸️ {pair} — NO TRADE\n\n'
                'Market conditions are too weak right now. Tap Scan Again shortly.'
                + hot_line
                + paper
            )

        if was_armed:
            return (
                f'⏸️ {pair} — NO NEW SIGNAL\n\n'
                'Preview didn’t confirm on this scan — any earlier signal is unaffected.'
                + hot_line
                + paper
            )

        return (
            f'⏸️ {pair} — NO TRADE\n\n'
            'No clear setup right now. Tap Scan Again in ~15s.'
            + hot_line
            + paper
        )

    icon = '🟢' if signal.direction == SignalDirection.UP else '🔴'
    disp_quality = 'STRONG' if quality == 'STRONG' else 'CONFIRMED'
    regime = str(decision.get('regime_label') or 'Exhaustion Reversal')
    payout_val = float(payout_pct or 85.0)

    display_tz = timezone(timedelta(hours=settings.display_timezone_offset_hours))
    tz_label = settings.display_timezone_label or 'UTC'
    raw_entry_dt = signal.entry_at or signal.created_at or datetime.now(timezone.utc)
    if raw_entry_dt.tzinfo is None:
        raw_entry_dt = raw_entry_dt.replace(tzinfo=timezone.utc)

    raw_win = decision.get('entry_window_seconds') or engine_meta.get('entry_window_seconds')
    if raw_win is not None:
        entry_win_s = max(2, min(15, int(raw_win)))
    elif signal.entry_window_start and signal.entry_window_end:
        delta_win = int(round((signal.entry_window_end - signal.entry_window_start).total_seconds()))
        entry_win_s = max(2, min(15, delta_win))
    else:
        entry_win_s = 4 if delay_s <= 15 else (10 if delay_s >= 60 else (8 if 'reversal' in regime.lower() or 'bounce' in regime.lower() else 6))

    local_entry = raw_entry_dt.astimezone(display_tz)
    local_deadline = (raw_entry_dt + timedelta(seconds=entry_win_s)).astimezone(display_tz)
    local_expiry = (raw_entry_dt + timedelta(seconds=delay_s + min(3, entry_win_s))).astimezone(display_tz)

    lines = [
        f'{icon} {signal.direction.value} — {pair}  •  {dur_lbl} (+{payout_val:.0f}%)',
        '',
        f'🕒 Enter: {local_entry.strftime("%H:%M:%S")} – {local_deadline.strftime("%H:%M:%S")} {tz_label} ({entry_win_s}s)',
    ]
    if entry_price is not None:
        lines.append(f'🎯 Ref: {format_price(entry_price, pair)}  •  Exp ~{local_expiry.strftime("%H:%M:%S")}')
    else:
        lines.append(f'⏱️ Exp ~{local_expiry.strftime("%H:%M:%S")} {tz_label}')

    fresh_v = engine_meta.get('fresh_venue_count')
    total_v = engine_meta.get('total_venue_count') or 6
    feeds_tag = f' ({int(fresh_v)}/{int(total_v)} feeds)' if fresh_v is not None and int(fresh_v) >= 2 else ''
    lines.append(f'🔥 {disp_quality}  •  {regime}{feeds_tag}')

    if mode != 'PAPER':
        lines.append('')
        lines.append(f'👉 Pick {dur_lbl} & tap {signal.direction.value} on BC.GAME.')

    return '\n'.join(lines) + paper
