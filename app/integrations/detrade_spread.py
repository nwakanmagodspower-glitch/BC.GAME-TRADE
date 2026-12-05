"""Authoritative catalog and live odds registry for BC.Game / DeTrade Classic High Low (type=1, Zero Spread)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
from typing import Any


@dataclass(frozen=True)
class SpreadPairSpec:
    game_market: str          # e.g. 'BTC/USD'
    detrade_symbol: str       # e.g. 'BTC-USD'
    binance_symbol: str       # e.g. 'BTCUSDT'
    display_name: str         # e.g. 'BTC/USD'
    price_decimals: int
    spread_decimals: int
    badge: str = ''


@dataclass(frozen=True)
class SpreadContractOption:
    symbol: str               # 'BTC/USD'
    delay_seconds: int        # 15, 30, 60, 120
    spread: float             # 0.0 for Classic High Low (type=1)
    high_odds_pct: float      # e.g. 85.0 (+85% net profit => 1.85x return)
    low_odds_pct: float       # e.g. 85.0
    online: bool = True
    source: str = 'BASELINE'  # 'LIVE_WS', 'LIVE_REST', or 'BASELINE'
    updated_monotonic: float = 0.0

    def odds_for_direction(self, direction_str: str) -> float:
        return self.high_odds_pct if direction_str.upper() == 'UP' else self.low_odds_pct

    def break_even_win_rate(self, direction_str: str = 'UP') -> float:
        odds = max(1.0, self.odds_for_direction(direction_str))
        return 100.0 / (100.0 + odds)


# Locked strictly to the 2 high-payout real crypto pairs on BC.GAME Classic High Low (type=1):
# DOGE (+65%/+75%), XRP (+50%/+60%), and smaller alts (+15%–+50%) carry prohibitive house edge,
# while STONKS is 100% synthetic with no external constituent order book.
SUPPORTED_SPREAD_PAIRS: dict[str, SpreadPairSpec] = {
    'BTC/USD': SpreadPairSpec(
        game_market='BTC/USD',
        detrade_symbol='BTC-USD',
        binance_symbol='BTCUSDT',
        display_name='BTC/USD',
        price_decimals=2,
        spread_decimals=2,
        badge='30s / 2m',
    ),
    'SOL/USD': SpreadPairSpec(
        game_market='SOL/USD',
        detrade_symbol='SOL-USD',
        binance_symbol='SOLUSDT',
        display_name='SOL/USD',
        price_decimals=5,
        spread_decimals=5,
        badge='30s (+80%)',
    ),
}

DETRADE_TO_GAME_MARKET: dict[str, str] = {
    spec.detrade_symbol.upper(): spec.game_market
    for spec in SUPPORTED_SPREAD_PAIRS.values()
}

BINANCE_TO_GAME_MARKET: dict[str, str] = {
    spec.binance_symbol.upper(): spec.game_market
    for spec in SUPPORTED_SPREAD_PAIRS.values()
}

# Verified live BC.GAME Classic High Low (type=1, zero spread) baseline contracts used before
# live /api/transaction/symbol/odds/list?symbol=<pair>&type=1 or /binaryOrder/odds/change arrives.
# 5s contracts are excluded as human-latency traps.
BASELINE_SPREAD_OPTIONS: dict[str, tuple[SpreadContractOption, ...]] = {
    'BTC/USD': (
        SpreadContractOption('BTC/USD', 30, 0.0, 85.0, 85.0),
        SpreadContractOption('BTC/USD', 60, 0.0, 75.0, 75.0),
        SpreadContractOption('BTC/USD', 120, 0.0, 80.0, 80.0),
    ),
    'SOL/USD': (
        SpreadContractOption('SOL/USD', 30, 0.0, 80.0, 80.0),
        SpreadContractOption('SOL/USD', 60, 0.0, 60.0, 60.0),
    ),
}


def normalize_game_market(raw: str | None, default: str = 'BTC/USD') -> str:
    if not raw:
        return default
    cleaned = raw.strip().upper()
    if cleaned in SUPPORTED_SPREAD_PAIRS:
        return cleaned
    if cleaned in DETRADE_TO_GAME_MARKET:
        return DETRADE_TO_GAME_MARKET[cleaned]
    if cleaned in BINANCE_TO_GAME_MARKET:
        return BINANCE_TO_GAME_MARKET[cleaned]
    slash = cleaned.replace('-', '/')
    if slash in SUPPORTED_SPREAD_PAIRS:
        return slash
    return default


def get_pair_spec(pair: str | None) -> SpreadPairSpec:
    key = normalize_game_market(pair)
    return SUPPORTED_SPREAD_PAIRS[key]


def format_duration_label(delay_seconds: int) -> str:
    sec = int(delay_seconds)
    if sec >= 60 and sec % 60 == 0:
        return f'{sec // 60}m'
    return f'{sec}s'


def format_price(value: float | None, pair: str | None) -> str:
    if value is None:
        return 'n/a'
    spec = get_pair_spec(pair)
    if spec.price_decimals <= 2:
        return f'${value:,.2f}'
    return f'${value:,.{spec.price_decimals}f}'


def format_spread(value: float | None, pair: str | None) -> str:
    if value is None:
        return 'n/a'
    if float(value) == 0.0:
        return '0.00 (Zero)'
    spec = get_pair_spec(pair)
    if spec.spread_decimals <= 2:
        return f'{value:.2f}'
    return f'{value:.{spec.spread_decimals}f}'.rstrip('0').rstrip('.')


class SpreadOddsRegistry:
    """In-memory live registry of DeTrade Classic High Low (type=1) options, market open/closed timers & sentiment."""

    def __init__(self) -> None:
        self._options: dict[tuple[str, int], SpreadContractOption] = {}
        self._pair_online: dict[str, bool] = {k: True for k in SUPPORTED_SPREAD_PAIRS}
        self._pair_order_open: dict[str, bool] = {k: True for k in SUPPORTED_SPREAD_PAIRS}
        self._pair_allow_trade_ms: dict[str, int | None] = {k: None for k in SUPPORTED_SPREAD_PAIRS}
        self._up_ratio: dict[str, float] = {}
        self._up_ratio_updated_mono: dict[str, float] = {}
        self._live_synced: dict[str, bool] = {k: False for k in SUPPORTED_SPREAD_PAIRS}
        self._live_synced_monotonic: dict[str, float] = {}
        for pair, opts in BASELINE_SPREAD_OPTIONS.items():
            for opt in opts:
                self._options[(pair, opt.delay_seconds)] = opt

    def is_live_synced(self, pair: str) -> bool:
        norm = normalize_game_market(pair)
        return bool(self._live_synced.get(norm, False))

    def update_symbol_status(
        self,
        symbol_or_payload: str | dict[str, Any],
        online: bool = True,
        order_enabled: bool = True,
        allow_trade_time_ms: int | None = None,
    ) -> None:
        if isinstance(symbol_or_payload, dict):
            raw_sym = str(symbol_or_payload.get('symbol') or '')
            norm = raw_sym.strip().upper().replace('-', '/')
            if norm not in SUPPORTED_SPREAD_PAIRS:
                return
            st = symbol_or_payload.get('onlineStatus', symbol_or_payload.get('status'))
            is_on = st in (1, True, '1', 'ONLINE') if st is not None else True
            ord_st = symbol_or_payload.get('orderStatus')
            is_ord = True if ord_st is None else ord_st in (1, True, '1', 'OPEN', 'ONLINE')
            raw_allow = symbol_or_payload.get('allowTradeTime')
            try:
                allow_ms = int(raw_allow) if raw_allow is not None else None
            except (TypeError, ValueError):
                allow_ms = None
            self._pair_online[norm] = bool(is_on)
            self._pair_order_open[norm] = bool(is_ord)
            self._pair_allow_trade_ms[norm] = allow_ms if (not is_ord and allow_ms) else None
            return

        norm = symbol_or_payload.strip().upper().replace('-', '/')
        if norm in SUPPORTED_SPREAD_PAIRS:
            self._pair_online[norm] = bool(online)
            self._pair_order_open[norm] = bool(order_enabled)
            self._pair_allow_trade_ms[norm] = (
                int(allow_trade_time_ms) if (not order_enabled and allow_trade_time_ms) else None
            )

    def get_reopen_time(self, pair: str, *, now: datetime | None = None) -> datetime | None:
        norm = normalize_game_market(pair)
        allow_ms = self._pair_allow_trade_ms.get(norm)
        if not allow_ms:
            return None
        reopen_dt = datetime.fromtimestamp(allow_ms / 1000.0, tz=timezone.utc)
        cur = now or datetime.now(timezone.utc)
        if reopen_dt <= cur:
            return None
        return reopen_dt

    def is_pair_online(self, pair: str, *, now: datetime | None = None) -> bool:
        norm = normalize_game_market(pair)
        if not self._pair_online.get(norm, True):
            return False
        if not self._pair_order_open.get(norm, True):
            allow_ms = self._pair_allow_trade_ms.get(norm)
            if allow_ms is None:
                return False
            cur = now or datetime.now(timezone.utc)
            if datetime.fromtimestamp(allow_ms / 1000.0, tz=timezone.utc) > cur:
                return False
        return True

    def format_closed_reason(
        self,
        pair: str,
        *,
        tz_offset_hours: int = 1,
        tz_label: str = 'WAT',
        now: datetime | None = None,
    ) -> str:
        norm = normalize_game_market(pair)
        cur = now or datetime.now(timezone.utc)
        reopen = self.get_reopen_time(norm, now=cur)
        if reopen is not None:
            rem_s = max(0, int((reopen - cur).total_seconds()))
            hrs, rem = divmod(rem_s, 3600)
            mins = rem // 60
            local_tz = timezone(timedelta(hours=tz_offset_hours))
            local_str = reopen.astimezone(local_tz).strftime('%H:%M')
            utc_str = reopen.strftime('%H:%M UTC')
            eta = f'{hrs}h {mins:02d}m' if hrs > 0 else f'{mins}m'
            return f'{norm} is temporarily closed on BC.GAME — reopens at {local_str} {tz_label} ({utc_str}, in {eta}).'
        return f'{norm} High Low contracts are currently closed on BC.GAME.'

    @staticmethod
    def _parse_odds_item(
        payload: dict[str, Any],
        *,
        default_symbol: str | None = None,
        source: str = 'LIVE_WS',
        now_mono: float | None = None,
    ) -> SpreadContractOption | None:
        raw_sym = payload.get('symbol') or default_symbol
        if not raw_sym:
            return None
        sym = str(raw_sym).strip().upper().replace('-', '/')
        if sym not in SUPPORTED_SPREAD_PAIRS:
            return None
        item_type = payload.get('type')
        # Ignore non-Binary (e.g. Spread type=3) frames if type is explicitly specified and != 1
        if item_type is not None:
            try:
                if int(item_type) != 1:
                    return None
            except (TypeError, ValueError):
                return None
        try:
            sec = int(payload.get('time') or payload.get('delaySeconds') or 0)
            high_odds = float(payload.get('highOdds') or payload.get('profitRate') or 0.0)
            low_odds = float(payload.get('lowOdds') or high_odds)
            if 0.0 < high_odds <= 10.0:
                high_odds = round(high_odds * 100.0, 4)
            if 0.0 < low_odds <= 10.0:
                low_odds = round(low_odds * 100.0, 4)
        except (TypeError, ValueError):
            return None
        # Exclude 5s human-latency traps and invalid odds
        if sec < 15 or high_odds <= 0.0 or low_odds <= 0.0:
            return None
        status_val = payload.get('status')
        is_active = status_val in (None, 1, True, '1', 'ONLINE')
        # NOTE: For Classic High Low (type=1), settlement is single-price (zero spread).
        # DeTrade's shared DB schema occasionally sends legacy placeholder "spread": "10"/"5"
        # strings on type=1 records that are NOT applied as a bid/ask spread in UI or rules.
        # Also do NOT force _pair_order_open=True here because DeTrade serves cached odds
        # even when symbol/list?type=1 marks orderStatus=False (Market Closed until allowTradeTime).
        return SpreadContractOption(
            symbol=sym,
            delay_seconds=sec,
            spread=0.0,
            high_odds_pct=high_odds,
            low_odds_pct=low_odds,
            online=is_active,
            source=source,
            updated_monotonic=time.monotonic() if now_mono is None else now_mono,
        )

    def update_odds_item(self, payload: dict[str, Any], *, source: str = 'LIVE_WS') -> bool:
        opt = self._parse_odds_item(payload, source=source)
        if opt is None:
            return False
        self._options[(opt.symbol, opt.delay_seconds)] = opt
        return True

    def replace_pair_odds(
        self,
        pair: str,
        items: list[dict[str, Any]],
        *,
        source: str = 'LIVE_REST',
    ) -> int:
        """Authoritatively replace all stored contracts for `pair` from a live DeTrade type=1 list.

        Purges any BASELINE or previously live timer that BC.GAME has dynamically removed (e.g. SOL 15s)
        so the bot can never emit a ghost timer absent from the trading screen.
        """
        norm = pair.strip().upper().replace('-', '/')
        if norm not in SUPPORTED_SPREAD_PAIRS:
            return 0
        now_mono = time.monotonic()
        parsed: dict[int, SpreadContractOption] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            opt = self._parse_odds_item(item, default_symbol=norm, source=source, now_mono=now_mono)
            if opt is not None and opt.symbol == norm:
                parsed[opt.delay_seconds] = opt

        stale_keys = [key for key in self._options if key[0] == norm and key[1] not in parsed]
        for key in stale_keys:
            del self._options[key]
        for sec, opt in parsed.items():
            self._options[(norm, sec)] = opt

        self._live_synced[norm] = True
        self._live_synced_monotonic[norm] = now_mono
        return len(parsed)

    def update_sentiment(self, symbol: str, up_ratio: float, *, now_mono: float | None = None) -> None:
        sym = symbol.strip().upper().replace('-', '/')
        if sym in SUPPORTED_SPREAD_PAIRS and 0.0 <= up_ratio <= 100.0:
            self._up_ratio[sym] = up_ratio
            self._up_ratio_updated_mono[sym] = time.monotonic() if now_mono is None else now_mono

    def get_up_ratio(self, pair: str, *, max_age_seconds: float = 120.0, now_mono: float | None = None) -> float | None:
        norm = normalize_game_market(pair)
        val = self._up_ratio.get(norm)
        if val is None:
            return None
        updated = self._up_ratio_updated_mono.get(norm)
        if updated is not None and max_age_seconds > 0.0:
            cur_m = time.monotonic() if now_mono is None else now_mono
            if (cur_m - updated) > max_age_seconds:
                return None
        return val

    def get_options_for_pair(self, pair: str, *, include_closed: bool = False) -> list[SpreadContractOption]:
        norm = normalize_game_market(pair)
        if not include_closed and not self.is_pair_online(norm):
            return []
        opts = [
            opt for (sym, _), opt in self._options.items()
            if sym == norm and opt.online and opt.delay_seconds >= 15 and (opt.high_odds_pct > 0 or opt.low_odds_pct > 0)
        ]
        return sorted(opts, key=lambda o: o.delay_seconds)

    def snapshot_summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        now_dt = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        for pair in SUPPORTED_SPREAD_PAIRS:
            is_open = self.is_pair_online(pair, now=now_dt)
            reopen_dt = self.get_reopen_time(pair, now=now_dt)
            opts = self.get_options_for_pair(pair, include_closed=True)
            synced_mono = self._live_synced_monotonic.get(pair)
            result[pair] = {
                'online': self._pair_online.get(pair, True),
                'order_open': is_open,
                'live_synced': self._live_synced.get(pair, False),
                'live_synced_age_seconds': (
                    round(max(0.0, now_mono - synced_mono), 1) if synced_mono is not None else None
                ),
                'reopen_at_utc': reopen_dt.isoformat() if reopen_dt else None,
                'up_ratio_pct': self._up_ratio.get(pair),
                'contracts': [
                    {
                        'time_s': o.delay_seconds,
                        'label': format_duration_label(o.delay_seconds),
                        'spread': o.spread,
                        'high_odds_pct': o.high_odds_pct,
                        'low_odds_pct': o.low_odds_pct,
                        'breakeven_wr_pct': round(o.break_even_win_rate('UP') * 100.0, 2),
                        'source': o.source,
                    }
                    for o in opts
                ],
            }
        return result


spread_odds_registry = SpreadOddsRegistry()
