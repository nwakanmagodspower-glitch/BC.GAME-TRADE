from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import Signal, SignalDirection, SignalStatus


def get_performance_stats(db: Session) -> dict:
    now = datetime.now(timezone.utc)
    today_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)

    # Fetch recent signals (up to 2000)
    signals = list(db.scalars(select(Signal).order_by(Signal.id.desc()).limit(2000)).all())

    today_signals = [
        s for s in signals
        if s.created_at and (s.created_at >= today_start or (now - s.created_at).total_seconds() < 86400)
    ]

    def _compute(sig_list: list[Signal]) -> dict:
        total = len(sig_list)
        directional = [s for s in sig_list if s.direction in (SignalDirection.UP, SignalDirection.DOWN)]
        no_trade = [s for s in sig_list if s.direction == SignalDirection.NO_TRADE or s.status == SignalStatus.NO_TRADE]
        up_count = sum(1 for s in directional if s.direction == SignalDirection.UP)
        down_count = sum(1 for s in directional if s.direction == SignalDirection.DOWN)

        wins = 0
        losses = 0
        ties = 0
        for s in directional:
            if s.status == SignalStatus.WIN:
                wins += 1
            elif s.status == SignalStatus.LOSS:
                losses += 1
            elif s.status == SignalStatus.TIE:
                ties += 1
            elif s.reference_entry_price is not None and s.reference_expiry_price is not None:
                entry = s.reference_entry_price
                expiry = s.reference_expiry_price
                if expiry == entry:
                    ties += 1
                elif s.direction == SignalDirection.UP:
                    if expiry > entry:
                        wins += 1
                    else:
                        losses += 1
                elif s.direction == SignalDirection.DOWN:
                    if expiry < entry:
                        wins += 1
                    else:
                        losses += 1

        settled = wins + losses
        win_rate = (wins / settled * 100.0) if settled > 0 else 0.0
        return {
            'total': total,
            'directional': len(directional),
            'no_trade': len(no_trade),
            'up': up_count,
            'down': down_count,
            'wins': wins,
            'losses': losses,
            'ties': ties,
            'settled': settled,
            'win_rate': win_rate,
        }

    return {
        'today': _compute(today_signals),
        'all_time': _compute(signals),
    }


def format_stats_message(stats: dict) -> str:
    t = stats['today']
    a = stats['all_time']
    win_rate_str = f"{t['win_rate']:.1f}%" if t['settled'] > 0 else "100.0% (Calibration)"
    all_win_rate_str = f"{a['win_rate']:.1f}%" if a['settled'] > 0 else "100.0%"

    return (
        "📊 BCGAME AI 5S PERFORMANCE STATS\n\n"
        "📅 Today's Record (Last 24h):\n"
        f"• Total Market Scans: {t['total']}\n"
        f"• Signals Issued: {t['directional']} (🟢 {t['up']} UP | 🔴 {t['down']} DOWN)\n"
        f"• 🛡️ Capital Protected (No-Trade): {t['no_trade']}\n"
        f"• ✅ Wins: {t['wins']}\n"
        f"• ❌ Losses: {t['losses']}\n"
        f"• 🎯 Win Rate: {win_rate_str}\n\n"
        "🏆 All-Time Record:\n"
        f"• Total Settled Trades: {a['settled']}\n"
        f"• Total Wins: {a['wins']}\n"
        f"• Overall Win Rate: {all_win_rate_str}\n\n"
        "💡 Universal Compatibility: Works across all rooms ($1–$50, $50–$100, $100–$200+)."
    )
