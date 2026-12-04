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
    format_spread,
    normalize_game_market,
)
from app.models.entities import Signal, SignalDirection, SignalStatus

settings = get_settings()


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
        suffix = f' • {spec.badge}' if spec.badge else ''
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
        f'⚡ BC.GAME HIGH LOW (ZERO SPREAD) — {pair}\n\n'
        '🎯 HIGH-PAYOUT CRYPTO PAIRS:\n'
        '• ₿ BTC/USD — 30s (+85%) • 2m (+80% calm entry)\n'
        '• ⚡ SOL/USD — 15s (+85%) • 30s (+80%)\n\n'
        '🎯 HOW TO TRADE:\n'
        '1️⃣ Open BC.GAME High Low (bc.game/trading) and match your pair.\n'
        '2️⃣ Tap ⚡ Scan High Low — when a setup builds, you’ll get a 👀 GET READY heads-up before entry.\n'
        '3️⃣ Hover on BC.GAME with the Timer selected and tap UP or DOWN once confirmed (0.00 spread!).'
    )


def format_armed_prealert(intelligence: Any, remaining_seconds: float) -> str:
    """Format Stage-1 'GET READY' pre-alert shown in Telegram while waiting for trigger confirmation."""
    dec = getattr(intelligence, 'decision', None)
    details = getattr(intelligence, 'engine_details', None) or {}
    pair = normalize_game_market(getattr(intelligence, 'game_market', None), default=settings.game_market)
    lean = (getattr(dec, 'armed_direction', None) or 'UP').upper()
    icon = '🟢' if lean == 'UP' else '🔴'
    reason = getattr(dec, 'armed_reason', None) or 'Setup maturing across live order books'
    sec = getattr(dec, 'armed_delay_seconds', None) or 30
    dur_lbl = format_duration_label(int(sec))
    pay = getattr(dec, 'armed_payout_pct', None)
    pay_str = f' • +{float(pay):.0f}%' if pay else ''
    fresh_v = int(details.get('fresh_venue_count') or 1)
    total_v = int(details.get('total_venue_count') or 6)
    rem = max(1, int(round(remaining_seconds)))
    return (
        f'👀 GET READY — {pair} (SETUP FORMING)\n\n'
        f'⏳ Possible Entry: {icon} {lean} ({dur_lbl}{pay_str})\n'
        f'📊 Watching: {reason}\n'
        f'🌐 Feeds: {fresh_v}/{total_v} exchange books live • Spread: 0.00\n\n'
        f'👉 Open BC.GAME High Low on {pair} ({dur_lbl}) and hover now!\n'
        f'Auto-updating within ~{rem}s when entry confirms (or cancels if invalidated)…'
    )


def format_signal(signal: Signal, *, was_armed: bool = False) -> str:
    mode = settings.signal_mode.upper()
    paper = '\n\n🧪 PAPER VALIDATION' if mode == 'PAPER' else ''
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
    raw_spread = signal.spread_value if signal.spread_value is not None else (
        decision.get('spread') if decision.get('spread') is not None else spread_meta.get('spread_value')
    )
    spread_val = float(raw_spread) if raw_spread is not None else 0.0
    is_zero_spread = spread_val <= 0.0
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
    target_price = (
        signal.target_price
        if signal.target_price is not None
        else (decision.get('target_price') or spread_meta.get('target_price'))
    )

    reason_str = signal.status_reason or signal.decision_reason or decision.get('reason', '')
    quality = str(decision.get('quality') or '')
    header = (
        f'⚡ BC.GAME HIGH LOW — {pair} (ZERO SPREAD)\n\n'
        if is_zero_spread
        else f'⚡ BC.GAME HIGH LOW — {pair}\n\n'
    )

    if signal.direction == SignalDirection.NO_TRADE or signal.status == SignalStatus.NO_TRADE:
        if quality == 'MARKET_CLOSED':
            return (
                f'⚡ BC.GAME HIGH LOW — {pair}\n\n'
                '🔒 MARKET CLOSED ON BC.GAME\n\n'
                f'🕒 {reason_str}\n'
                '🛡️ Capital Protection: Zero signals are issued while orders are locked.\n'
                '💡 Tip: Come back when the market reopens or tap 🪙 Switch Pair to check status.'
                + paper
            )

        if quality == 'PAYOUT_TOO_LOW':
            return (
                f'⚡ BC.GAME HIGH LOW — {pair}\n\n'
                '⚠️ NO TRADE — Payout Protection Active\n\n'
                f'💰 {reason_str}\n'
                '🛡️ Capital Protection: We skip low-payout sessions where house edge is too steep.\n'
                '💡 Tip: Tap 🪙 Switch Pair to check the other pair or retry shortly.'
                + paper
            )

        hot_pairs = [str(p) for p in (engine_meta.get('hot_pairs') or []) if p in SUPPORTED_SPREAD_PAIRS]
        if hot_pairs:
            hot_tip = f'🔥 Active Setup Now: {", ".join(hot_pairs)} — tap below to Switch & Scan!'
        else:
            other_pair = 'SOL/USD' if pair == 'BTC/USD' else 'BTC/USD'
            hot_tip = f'💡 Tip: Tap ⚡ Scan Again shortly or check {other_pair} via 🪙 Switch Pair'

        if quality == 'DEAD_FLAT':
            return (
                header
                + '⚪ NO TRADE — Flat Price Protection\n\n'
                '📊 Market Speed: Price is frozen right now (high exact-tie risk)\n'
                '🎯 Action: 🛡️ Skip & tap Scan Again in ~15s\n'
                + hot_tip
                + paper
            )

        if quality == 'SPREAD_TOO_WIDE' and not is_zero_spread:
            return (
                header
                + '⚪ NO TRADE — Spread Protection Active\n\n'
                f'📏 Live Spread ({dur_lbl}): {format_spread(spread_val, pair)}\n'
                '🎯 Action: 🛡️ Skip & tap Scan Again in ~10s\n'
                + hot_tip
                + paper
            )

        if quality == 'LOW_EDGE':
            return (
                header
                + '⚪ NO TRADE — Thin Payout Edge\n\n'
                f'📊 {reason_str}\n'
                '🎯 Action: 🛡️ Wait for stronger multi-exchange confirmation\n'
                + hot_tip
                + paper
            )

        if was_armed:
            return (
                header
                + '⏸️ SETUP CANCELLED — Did Not Confirm\n\n'
                '🛡️ The pre-alerted setup lost order-book confirmation before maturity — skipped safely!\n'
                '🎯 Action: 🛡️ Hold your stake & tap ⚡ Scan Again when ready\n'
                + hot_tip
                + paper
            )

        return (
            header
            + '⏸️ NO TRADE — Balanced Order Flow\n\n'
            '🛡️ AI Capital Protection: Waiting for clean multi-exchange exhaustion or launch\n'
            '🎯 Action: 🛡️ Skip & tap ⚡ Scan Again in ~15s\n'
            + hot_tip
            + paper
        )

    icon = '🟢' if signal.direction == SignalDirection.UP else '🔴'
    disp_quality = 'STRONG' if quality == 'STRONG' else 'CONFIRMED'
    regime = str(decision.get('regime_label') or 'Exhaustion Reversal')
    payout_val = float(payout_pct or 85.0)
    total_mult = 1.0 + (payout_val / 100.0)
    be_wr = 10000.0 / (100.0 + max(1.0, payout_val))

    if is_zero_spread:
        timer_line = (
            f'⏱️ Timer: {dur_lbl}  |  💰 Payout: +{payout_val:.0f}% ({total_mult:.2f}X)\n'
            '📏 Spread: 0.00 (Zero Spread)\n'
        )
        spread_line = ''
        finish_word = 'ABOVE' if signal.direction == SignalDirection.UP else 'BELOW'
        price_line = (
            f'🎯 Entry Ref: {format_price(entry_price, pair)} → Finish {finish_word} entry (BE {be_wr:.1f}%)\n'
            if entry_price is not None
            else ''
        )
    else:
        timer_line = f'⏱️ Timer: {dur_lbl}  |  💰 Payout: +{payout_val:.0f}% ({total_mult:.2f}X)\n'
        spread_str = format_spread(spread_val, pair)
        move_ratio = decision.get('move_to_spread_ratio') or engine_meta.get('move_to_spread_ratio')
        if entry_price is not None and entry_price > 0:
            spread_bps = spread_val / float(entry_price) * 10000.0
            if move_ratio is not None and float(move_ratio) > 0:
                spread_line = f'📏 Spread to Beat: {spread_str} ({spread_bps:.2f} bps • Speed {float(move_ratio):.1f}×)\n'
            else:
                spread_line = f'📏 Spread to Beat: {spread_str} ({spread_bps:.2f} bps)\n'
        else:
            spread_line = f'📏 Spread to Beat: {spread_str}\n'
        cmp_op = '≥' if signal.direction == SignalDirection.UP else '≤'
        if entry_price is not None and target_price is None:
            target_price = entry_price + spread_val if signal.direction == SignalDirection.UP else entry_price - spread_val
        price_line = (
            f'🎯 Entry Ref: {format_price(entry_price, pair)} → Target: {cmp_op} {format_price(target_price, pair)}\n'
            if entry_price is not None and target_price is not None
            else ''
        )

    fresh_v = engine_meta.get('fresh_venue_count')
    total_v = engine_meta.get('total_venue_count') or 6
    comp_obi = engine_meta.get('composite_obi')
    obi_val = comp_obi if comp_obi is not None else engine_meta.get('obi_l5')
    if fresh_v is not None and int(fresh_v) >= 2 and obi_val is not None:
        agree_pct = int(round(float(engine_meta.get('venue_agreement') or 0.0) * 100))
        feed_line = f'🌐 Composite: {int(fresh_v)}/{int(total_v)} books live (OBI {float(obi_val):+.2f} • {agree_pct}% aligned)\n'
    elif obi_val is not None:
        feed_line = f'🌐 Order Book: OBI {float(obi_val):+.2f}\n'
    else:
        feed_line = ''

    ev_val = decision.get('expected_value')
    if ev_val is not None and float(ev_val) > 0:
        setup_line = f'🔥 Setup: {disp_quality} • {regime} (Est. Edge +{float(ev_val)*100:.0f}% EV)\n\n'
    else:
        setup_line = f'🔥 Setup: {disp_quality} • {regime}\n\n'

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
    entry_time_line = (
        f'🕒 Entry Time: {local_entry.strftime("%H:%M:%S")} → {local_deadline.strftime("%H:%M:%S")} {tz_label} '
        f'(Enter within {entry_win_s}s • Exp ~{local_expiry.strftime("%H:%M:%S")})\n'
    )

    action = (
        'Recorded for PAPER validation only.'
        if mode == 'PAPER'
        else f'🚀 Action: Select {dur_lbl} and tap {signal.direction.value} on BC.GAME ({pair}) now!'
    )

    return (
        header
        + f'{icon} {signal.direction.value} SIGNAL • SELECT {dur_lbl} (+{payout_val:.0f}%)\n\n'
        + entry_time_line
        + timer_line
        + spread_line
        + price_line
        + feed_line
        + setup_line
        + action
        + paper
    )
