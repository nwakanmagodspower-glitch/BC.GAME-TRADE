from __future__ import annotations

from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import get_settings
from app.integrations.bcgame import bcgame_adapter
from app.integrations.detrade_spread import (
    SUPPORTED_SPREAD_PAIRS,
    format_price,
    format_spread,
    normalize_game_market,
)
from app.models.entities import Signal, SignalDirection, SignalStatus

settings = get_settings()


def build_scan_prompt_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if bcgame_adapter.spread_url:
        rows.append([InlineKeyboardButton('🚀 Open High/Low Spread', url=bcgame_adapter.spread_url)])
    rows.append([
        InlineKeyboardButton('⚡ Scan Spread Signal', callback_data='menu:scan_now'),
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
        rows.append([InlineKeyboardButton('🚀 Open High/Low Spread', url=bcgame_adapter.spread_url)])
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
        rows.append([InlineKeyboardButton('🚀 Open High/Low Spread', url=bcgame_adapter.spread_url)])
    rows.append([InlineKeyboardButton(f'⚡ Scan {active} Now', callback_data='menu:scan_now')])
    return InlineKeyboardMarkup(rows)


def format_scan_context(current_pair: str | None = None) -> str:
    pair = normalize_game_market(current_pair, default=settings.game_market)
    return (
        f'⚡ BCGAME HIGH/LOW SPREAD — {pair}\n\n'
        '🎯 SUPPORTED CRYPTO PAIRS:\n'
        '• 🏆 XRP/USD (15s / 30s — Tightest Spread Edge)\n'
        '• ⚡ SOL/USD (15s / 30s — Fast Liquidity)\n'
        '• ₿ BTC/USD (30s — Default Chart)\n'
        '• 🐕 DOGE/USD (15s / 30s — Up to +120%)\n\n'
        '🎯 HOW TO TRADE:\n'
        '1️⃣ Open BC.GAME High/Low Spread and match your chart to your selected pair.\n'
        '2️⃣ Tap ⚡ Scan Spread Signal anytime (unlimited concurrent trades allowed).\n'
        '3️⃣ Select the exact Timer (e.g. 15s or 30s) shown on the signal and tap UP or DOWN immediately!'
    )


def format_signal(signal: Signal) -> str:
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
    delay_s = signal.delay_seconds or decision.get('delay_seconds') or spread_meta.get('delay_seconds') or settings.default_expiry_seconds
    spread_val = signal.spread_value if signal.spread_value is not None else (decision.get('spread') or spread_meta.get('spread_value'))
    payout_pct = signal.payout_pct if signal.payout_pct is not None else (decision.get('payout_pct') or spread_meta.get('payout_pct') or 110.0)
    entry_price = signal.reference_entry_price if signal.reference_entry_price is not None else (decision.get('entry_price') or spread_meta.get('entry_price'))
    target_price = signal.target_price if signal.target_price is not None else (decision.get('target_price') or spread_meta.get('target_price'))

    spread_str = format_spread(spread_val, pair)
    reason_str = signal.status_reason or signal.decision_reason or decision.get('reason', '')
    quality = str(decision.get('quality') or '')

    if signal.direction == SignalDirection.NO_TRADE or signal.status == SignalStatus.NO_TRADE:
        hot_pairs = [str(p) for p in (engine_meta.get('hot_pairs') or []) if p]
        if hot_pairs:
            hot_tip = f'🔥 Active Setup Now: {", ".join(hot_pairs)} — tap 🪙 Switch Pair!'
        elif 'hot_pairs' in engine_meta:
            hot_tip = '💡 Tip: All 4 pairs are quiet right now — tap ⚡ Scan Again in ~10s'
        elif quality == 'SPREAD_TOO_WIDE' or 'spread' in reason_str.lower():
            hot_tip = '💡 Tip: You can also tap 🪙 Switch Pair to check XRP/USD or SOL/USD'
        else:
            hot_tip = '💡 Tip: Tap ⚡ Scan Again shortly or switch coins via 🪙 Switch Pair'

        if quality == 'SPREAD_TOO_WIDE' or 'spread' in reason_str.lower():
            return (
                f'⚡ BCGAME HIGH/LOW SPREAD — {pair}\n\n'
                '⚪ NO TRADE — Spread Protection Active\n\n'
                f'📏 Live Spread ({delay_s}s): {spread_str}\n'
                '📊 Market Speed: Current movement is too small to clear the spread safely\n'
                '🎯 Action: 🛡️ Skip & tap Scan again in ~10s\n'
                + hot_tip
                + paper
            )

        return (
            f'⚡ BCGAME HIGH/LOW SPREAD — {pair}\n\n'
            '⏸️ NO TRADE — Balanced Order Flow\n\n'
            '🛡️ AI Capital Protection: Waiting for clean breakout momentum\n'
            '🎯 Action: 🛡️ Skip & tap Scan again in ~10s\n'
            + hot_tip
            + paper
        )

    icon = '🟢' if signal.direction == SignalDirection.UP else '🔴'
    disp_quality = 'STRONG' if quality == 'STRONG' else 'CONFIRMED'
    regime = str(decision.get('regime_label') or 'Order-Book Launch')
    payout_val = float(payout_pct or 110.0)
    total_mult = 1.0 + (payout_val / 100.0)

    move_ratio = decision.get('move_to_spread_ratio') or engine_meta.get('move_to_spread_ratio')
    if spread_val is not None and entry_price is not None and entry_price > 0:
        spread_bps = float(spread_val) / float(entry_price) * 10000.0
        if move_ratio is not None and float(move_ratio) > 0:
            spread_line = f'📏 Spread to Beat: {spread_str} ({spread_bps:.2f} bps • Speed {float(move_ratio):.1f}×)\n'
        else:
            spread_line = f'📏 Spread to Beat: {spread_str} ({spread_bps:.2f} bps)\n'
    else:
        spread_line = f'📏 Spread to Beat: {spread_str}\n'

    ev_val = decision.get('expected_value')
    if ev_val is not None and float(ev_val) > 0:
        setup_line = f'🔥 Setup: {disp_quality} • {regime} (Est. Edge +{float(ev_val)*100:.0f}% EV)\n\n'
    else:
        setup_line = f'🔥 Setup: {disp_quality} • {regime}\n\n'

    cmp_op = '≥' if signal.direction == SignalDirection.UP else '≤'
    if entry_price is not None and target_price is None and spread_val is not None:
        target_price = entry_price + spread_val if signal.direction == SignalDirection.UP else entry_price - spread_val

    price_line = ''
    if entry_price is not None and target_price is not None:
        price_line = f'🎯 Entry Ref: {format_price(entry_price, pair)} → Target: {cmp_op} {format_price(target_price, pair)}\n'

    # Dynamic Entry Time Window in configured local timezone (WAT / UTC+1):
    # - 15s fast bursts -> 2s window
    # - 30s Order-Book Launches -> 4s window
    # - 30s/60s Exhaustion Reversals / Support Bounces -> 5s window
    display_tz = timezone(timedelta(hours=settings.display_timezone_offset_hours))
    tz_label = settings.display_timezone_label or 'UTC'
    raw_entry_dt = signal.entry_at or signal.created_at or datetime.now(timezone.utc)
    if raw_entry_dt.tzinfo is None:
        raw_entry_dt = raw_entry_dt.replace(tzinfo=timezone.utc)

    raw_win = decision.get('entry_window_seconds') or engine_meta.get('entry_window_seconds')
    if raw_win is not None:
        entry_win_s = max(2, min(10, int(raw_win)))
    elif signal.entry_window_start and signal.entry_window_end:
        delta_win = int(round((signal.entry_window_end - signal.entry_window_start).total_seconds()))
        entry_win_s = max(2, min(10, delta_win))
    else:
        entry_win_s = 2 if int(delay_s) <= 15 else (5 if 'reversal' in regime.lower() or 'bounce' in regime.lower() else 4)

    local_entry = raw_entry_dt.astimezone(display_tz)
    local_deadline = (raw_entry_dt + timedelta(seconds=entry_win_s)).astimezone(display_tz)
    local_expiry = (raw_entry_dt + timedelta(seconds=int(delay_s) + min(3, entry_win_s))).astimezone(display_tz)
    entry_time_line = (
        f'🕒 Entry Time: {local_entry.strftime("%H:%M:%S")} → {local_deadline.strftime("%H:%M:%S")} {tz_label} '
        f'(Enter within {entry_win_s}s • Exp ~{local_expiry.strftime("%H:%M:%S")})\n'
    )

    action = (
        'Recorded for PAPER validation only.'
        if mode == 'PAPER'
        else f'🚀 Action: Select {delay_s}s and tap {signal.direction.value} on BC.GAME ({pair}) now!'
    )

    return (
        f'⚡ BCGAME HIGH/LOW SPREAD — {pair}\n\n'
        f'{icon} {signal.direction.value} SIGNAL • SELECT {delay_s}s (+{payout_val:.0f}%)\n\n'
        + entry_time_line
        + f'⏱️ Timer: {delay_s}s  |  💰 Payout: +{payout_val:.0f}% ({total_mult:.2f}X)\n'
        + spread_line
        + price_line
        + setup_line
        + action
        + paper
    )
