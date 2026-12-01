"""Authoritative catalog and live odds registry for BC.Game / DeTrade High Low Spread (type=3)."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any


@dataclass(frozen=True)
class SpreadPairSpec:
    game_market: str          # e.g. 'XRP/USD'
    detrade_symbol: str       # e.g. 'XRP-USD'
    binance_symbol: str       # e.g. 'XRPUSDT'
    display_name: str         # e.g. 'XRP/USD'
    price_decimals: int
    spread_decimals: int
    badge: str = ''


@dataclass(frozen=True)
class SpreadContractOption:
    symbol: str               # 'XRP/USD'
    delay_seconds: int        # 15, 30, 60
    spread: float             # e.g. 0.00003
    high_odds_pct: float      # e.g. 110.0 (+110% net profit => 2.10x return)
    low_odds_pct: float       # e.g. 110.0
    online: bool = True
    source: str = 'BASELINE'  # 'LIVE_WS', 'LIVE_REST', or 'BASELINE'
    updated_monotonic: float = 0.0

    def odds_for_direction(self, direction_str: str) -> float:
        return self.high_odds_pct if direction_str.upper() == 'UP' else self.low_odds_pct

    def break_even_win_rate(self, direction_str: str = 'UP') -> float:
        odds = max(1.0, self.odds_for_direction(direction_str))
        return 100.0 / (100.0 + odds)


SUPPORTED_SPREAD_PAIRS: dict[str, SpreadPairSpec] = {
    'BTC/USD': SpreadPairSpec(
        game_market='BTC/USD',
        detrade_symbol='BTC-USD',
        binance_symbol='BTCUSDT',
        display_name='BTC/USD',
        price_decimals=2,
        spread_decimals=2,
        badge='Default Chart',
    ),
    'XRP/USD': SpreadPairSpec(
        game_market='XRP/USD',
        detrade_symbol='XRP-USD',
        binance_symbol='XRPUSDT',
        display_name='XRP/USD',
        price_decimals=5,
        spread_decimals=5,
        badge='Best Spread Edge',
    ),
    'SOL/USD': SpreadPairSpec(
        game_market='SOL/USD',
        detrade_symbol='SOL-USD',
        binance_symbol='SOLUSDT',
        display_name='SOL/USD',
        price_decimals=4,
        spread_decimals=4,
        badge='Fast Liquidity',
    ),
    'DOGE/USD': SpreadPairSpec(
        game_market='DOGE/USD',
        detrade_symbol='DOGE-USD',
        binance_symbol='DOGEUSDT',
        display_name='DOGE/USD',
        price_decimals=6,
        spread_decimals=6,
        badge='High Multiplier',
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

# Empirically observed live DeTrade High Low Spread (type=3) options used as cold-start
# fallback before live /api/transaction/symbol/odds/list?type=3 or /binarySpreadOrder/odds/change arrives.
BASELINE_SPREAD_OPTIONS: dict[str, tuple[SpreadContractOption, ...]] = {
    'BTC/USD': (
        SpreadContractOption('BTC/USD', 30, 5.7, 115.0, 115.0),
        SpreadContractOption('BTC/USD', 60, 7.3, 100.0, 100.0),
    ),
    'XRP/USD': (
        SpreadContractOption('XRP/USD', 15, 0.00003, 110.0, 110.0),
        SpreadContractOption('XRP/USD', 30, 0.00006, 115.0, 115.0),
    ),
    'SOL/USD': (
        SpreadContractOption('SOL/USD', 15, 0.0027, 110.0, 110.0),
        SpreadContractOption('SOL/USD', 30, 0.0053, 105.0, 105.0),
    ),
    'DOGE/USD': (
        SpreadContractOption('DOGE/USD', 15, 0.000002, 110.0, 110.0),
        SpreadContractOption('DOGE/USD', 30, 0.000004, 120.0, 120.0),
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
    spec = get_pair_spec(pair)
    if spec.spread_decimals <= 2:
        return f'{value:.2f}'
    return f'{value:.{spec.spread_decimals}f}'.rstrip('0').rstrip('.')


class SpreadOddsRegistry:
    """In-memory live registry of DeTrade High/Low Spread options, crowd sentiment, and pair status."""

    def __init__(self) -> None:
        self._options: dict[tuple[str, int], SpreadContractOption] = {}
        self._pair_online: dict[str, bool] = {k: True for k in SUPPORTED_SPREAD_PAIRS}
        self._up_ratio: dict[str, float] = {}
        for pair, opts in BASELINE_SPREAD_OPTIONS.items():
            for opt in opts:
                self._options[(pair, opt.delay_seconds)] = opt

    def update_symbol_status(
        self,
        symbol_or_payload: str | dict[str, Any],
        online: bool = True,
        order_enabled: bool = True,
    ) -> None:
        if isinstance(symbol_or_payload, dict):
            raw_sym = str(symbol_or_payload.get('symbol') or '')
            st = symbol_or_payload.get('status')
            ord_st = symbol_or_payload.get('orderStatus', st)
            is_on = st in (1, True, '1', 'ONLINE')
            is_ord = ord_st in (None, 1, True, '1', 'ONLINE')
            norm = raw_sym.strip().upper().replace('-', '/')
            if norm in SUPPORTED_SPREAD_PAIRS:
                self._pair_online[norm] = bool(is_on and is_ord)
            return
        norm = symbol_or_payload.strip().upper().replace('-', '/')
        if norm in SUPPORTED_SPREAD_PAIRS:
            self._pair_online[norm] = bool(online and order_enabled)

    def is_pair_online(self, pair: str) -> bool:
        norm = normalize_game_market(pair)
        return self._pair_online.get(norm, True)

    def update_odds_item(self, payload: dict[str, Any], *, source: str = 'LIVE_WS') -> bool:
        raw_sym = payload.get('symbol')
        if not raw_sym:
            return False
        sym = str(raw_sym).strip().upper().replace('-', '/')
        if sym not in SUPPORTED_SPREAD_PAIRS:
            return False
        try:
            sec = int(payload.get('time') or payload.get('delaySeconds') or 0)
            spread = float(payload.get('spread') or 0.0)
            high_odds = float(payload.get('highOdds') or payload.get('profitRate') or 100.0)
            low_odds = float(payload.get('lowOdds') or high_odds)
            if 0.0 < high_odds <= 10.0:
                high_odds = round(high_odds * 100.0, 4)
            if 0.0 < low_odds <= 10.0:
                low_odds = round(low_odds * 100.0, 4)
        except (TypeError, ValueError):
            return False
        # Exclude 5s human-latency trap unless explicitly configured >= 10s
        if sec < 10 or spread <= 0:
            return False
        status_val = payload.get('status')
        is_active = status_val in (None, 1, True, '1', 'ONLINE')
        self._options[(sym, sec)] = SpreadContractOption(
            symbol=sym,
            delay_seconds=sec,
            spread=spread,
            high_odds_pct=high_odds,
            low_odds_pct=low_odds,
            online=is_active,
            source=source,
            updated_monotonic=time.monotonic(),
        )
        return True

    def update_sentiment(self, symbol: str, up_ratio: float) -> None:
        sym = symbol.strip().upper().replace('-', '/')
        if sym in SUPPORTED_SPREAD_PAIRS and 0.0 <= up_ratio <= 100.0:
            self._up_ratio[sym] = up_ratio

    def get_up_ratio(self, pair: str) -> float | None:
        return self._up_ratio.get(normalize_game_market(pair))

    def get_options_for_pair(self, pair: str) -> list[SpreadContractOption]:
        norm = normalize_game_market(pair)
        if not self.is_pair_online(norm):
            return []
        opts = [
            opt for (sym, _), opt in self._options.items()
            if sym == norm and opt.online and opt.delay_seconds >= 10 and opt.spread > 0
        ]
        return sorted(opts, key=lambda o: o.delay_seconds)

    def snapshot_summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for pair in SUPPORTED_SPREAD_PAIRS:
            opts = self.get_options_for_pair(pair)
            result[pair] = {
                'online': self.is_pair_online(pair),
                'up_ratio_pct': self._up_ratio.get(pair),
                'contracts': [
                    {
                        'time_s': o.delay_seconds,
                        'spread': o.spread,
                        'high_odds_pct': o.high_odds_pct,
                        'low_odds_pct': o.low_odds_pct,
                        'source': o.source,
                    }
                    for o in opts
                ],
            }
        return result


spread_odds_registry = SpreadOddsRegistry()
