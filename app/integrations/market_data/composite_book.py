"""Multi-exchange public order-book collector mirroring DeTrade's 12-exchange Composite Index.

Streams lightweight, full-snapshot (zero delta-drift) public order books for BTC/USD and SOL/USD from:
  1. Binance USDT-M Futures  (@depth5@100ms — direct DeTrade derivative constituent)
  2. OKX Spot                (books5 — direct DeTrade spot constituent)
  3. OKX USDT-M Swap         (books5 — direct DeTrade derivative constituent)
  4. Bybit Spot              (orderbook.1 — direct DeTrade spot constituent)
  5. Bybit Linear Perpetual  (orderbook.1 — fast derivative price-discovery radar)

Combined with the existing Binance Spot collector (in MarketDataService), this tracks 5 of DeTrade's
exact named constituent venues (plus Bybit Linear = 6 real order books per coin) using exponential
depth weighting and outlier rejection (>10% from median), matching DeTrade's published index formula.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import math
from statistics import median
import time
from typing import Any

import websockets

from app.core.config import get_settings

settings = get_settings()

# Cap single-level notional order size to $1M to mirror DeTrade's published composite book rule.
_MAX_LEVEL_NOTIONAL_USD = 1_000_000.0
# Relative weight per venue reflecting DeTrade representation & price-discovery leadership.
_VENUE_WEIGHTS: dict[str, float] = {
    'binance_spot': 0.24,
    'binance_fut': 0.24,
    'okx_spot': 0.14,
    'okx_swap': 0.16,
    'bybit_spot': 0.10,
    'bybit_fut': 0.12,
}
_FUTURES_VENUES = frozenset({'binance_fut', 'okx_swap', 'bybit_fut'})
_SPOT_VENUES = frozenset({'binance_spot', 'okx_spot', 'bybit_spot'})

_BINANCE_FUT_MAP = {'BTCUSDT': 'BTC/USD', 'SOLUSDT': 'SOL/USD'}
_OKX_SPOT_MAP = {'BTC-USDT': 'BTC/USD', 'SOL-USDT': 'SOL/USD'}
_OKX_SWAP_MAP = {'BTC-USDT-SWAP': 'BTC/USD', 'SOL-USDT-SWAP': 'SOL/USD'}
_BYBIT_MAP = {'BTCUSDT': 'BTC/USD', 'SOLUSDT': 'SOL/USD'}


@dataclass(frozen=True)
class VenueBookState:
    venue: str
    pair: str
    mid: float
    microprice: float
    obi: float
    best_bid: float
    best_ask: float
    best_bid_qty: float = 0.0
    best_ask_qty: float = 0.0
    updated_monotonic: float = 0.0


@dataclass(frozen=True)
class CompositeBookSnapshot:
    pair: str
    composite_mid: float | None
    composite_obi: float
    futures_mid: float | None
    spot_mid: float | None
    futures_lead_bps: float
    venue_agreement: float
    fresh_venue_count: int
    total_venue_count: int
    fresh_venues: tuple[str, ...]
    per_venue_obi: dict[str, float]


def compute_exp_weighted_obi(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
) -> tuple[float, float, float]:
    """Return (mid, microprice, exp_weighted_obi) with $1M per-level notional cap."""
    valid_bids = [(p, q) for p, q in bids if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0]
    valid_asks = [(p, q) for p, q in asks if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0]
    if not valid_bids or not valid_asks:
        return 0.0, 0.0, 0.0

    best_bid, bid_q0 = valid_bids[0]
    best_ask, ask_q0 = valid_asks[0]
    # Reject crossed books (DeTrade Step 3 rule)
    if best_bid >= best_ask:
        return 0.0, 0.0, 0.0

    mid = 0.5 * (best_bid + best_ask)
    top_tot = bid_q0 + ask_q0
    micro = (bid_q0 * best_ask + ask_q0 * best_bid) / top_tot if top_tot > 0 else mid

    # Cap each level size to $1M notional and apply exponential decay w_k = exp(-0.55 * k)
    wb = 0.0
    for idx, (p, q) in enumerate(valid_bids[:5]):
        capped_notional = min(p * q, _MAX_LEVEL_NOTIONAL_USD)
        wb += capped_notional * math.exp(-0.55 * idx)
    wa = 0.0
    for idx, (p, q) in enumerate(valid_asks[:5]):
        capped_notional = min(p * q, _MAX_LEVEL_NOTIONAL_USD)
        wa += capped_notional * math.exp(-0.55 * idx)

    denom = wb + wa
    obi = (wb - wa) / denom if denom > 0 else 0.0
    return mid, micro, max(-1.0, min(1.0, obi))


class CompositeOrderBookService:
    """Zero-auth public multi-exchange order-book aggregator for BTC/USD and SOL/USD."""

    def __init__(self) -> None:
        self._books: dict[tuple[str, str], VenueBookState] = {}
        # 100ms-bucketed rolling mid history (~30s) for futures-vs-spot lead-lag computation
        self._fut_history: dict[str, deque[tuple[float, float]]] = {
            'BTC/USD': deque(maxlen=320),
            'SOL/USD': deque(maxlen=320),
        }
        self._spot_history: dict[str, deque[tuple[float, float]]] = {
            'BTC/USD': deque(maxlen=320),
            'SOL/USD': deque(maxlen=320),
        }
        self._last_fut_bucket: dict[str, int] = {}
        self._last_spot_bucket: dict[str, int] = {}
        self._connected: dict[str, bool] = {
            'binance_fut': False,
            'okx': False,
            'bybit_spot': False,
            'bybit_fut': False,
        }
        self._last_errors: dict[str, str | None] = {
            'binance_fut': None,
            'okx': None,
            'bybit_spot': None,
            'bybit_fut': None,
        }
        self._tasks: list[asyncio.Task[Any]] = []
        self._stop = asyncio.Event()

    def record_venue_book(
        self,
        venue: str,
        pair: str,
        bids: list[tuple[float, float]],
        asks: list[tuple[float, float]],
        *,
        now_mono: float | None = None,
    ) -> bool:
        mid, micro, obi = compute_exp_weighted_obi(bids, asks)
        if mid <= 0:
            return False
        now_m = time.monotonic() if now_mono is None else now_mono
        state = VenueBookState(
            venue=venue,
            pair=pair,
            mid=mid,
            microprice=micro,
            obi=obi,
            best_bid=bids[0][0],
            best_ask=asks[0][0],
            best_bid_qty=bids[0][1],
            best_ask_qty=asks[0][1],
            updated_monotonic=now_m,
        )
        self._books[(pair, venue)] = state
        bucket = int(now_m * 10.0)  # 100ms bucket
        if venue in _FUTURES_VENUES:
            f_mids = [
                st.mid for (p, v), st in self._books.items()
                if p == pair and v in _FUTURES_VENUES and (now_m - st.updated_monotonic) <= 3.5
            ]
            if f_mids:
                agg_mid = median(f_mids)
                hist = self._fut_history.setdefault(pair, deque(maxlen=320))
                if self._last_fut_bucket.get(pair) == bucket and hist:
                    hist[-1] = (now_m, agg_mid)
                else:
                    hist.append((now_m, agg_mid))
                    self._last_fut_bucket[pair] = bucket
        elif venue in _SPOT_VENUES:
            s_mids = [
                st.mid for (p, v), st in self._books.items()
                if p == pair and v in _SPOT_VENUES and (now_m - st.updated_monotonic) <= 3.5
            ]
            if s_mids:
                agg_mid = median(s_mids)
                hist = self._spot_history.setdefault(pair, deque(maxlen=320))
                if self._last_spot_bucket.get(pair) == bucket and hist:
                    hist[-1] = (now_m, agg_mid)
                else:
                    hist.append((now_m, agg_mid))
                    self._last_spot_bucket[pair] = bucket
        return True

    def record_spot_mid(self, pair: str, mid: float, *, now_mono: float | None = None) -> None:
        """Record a 100ms-bucketed spot mid (e.g. from Binance Spot) so futures-vs-spot lead stays hydrated."""
        if not math.isfinite(mid) or mid <= 0:
            return
        norm_pair = pair.strip().upper().replace('-', '/')
        if norm_pair not in self._spot_history:
            return
        now_m = time.monotonic() if now_mono is None else now_mono
        bucket = int(now_m * 10.0)
        hist = self._spot_history[norm_pair]
        if self._last_spot_bucket.get(norm_pair) == bucket and hist:
            hist[-1] = (now_m, mid)
        else:
            hist.append((now_m, mid))
            self._last_spot_bucket[norm_pair] = bucket

    @staticmethod
    def _history_price_at(hist: deque[tuple[float, float]], target_mono: float) -> float | None:
        if not hist or hist[0][0] > target_mono + 0.8:
            return None
        chosen: float | None = None
        for ts_m, price in hist:
            if ts_m <= target_mono:
                chosen = price
            else:
                break
        return chosen

    def get_snapshot(
        self,
        pair: str,
        *,
        binance_spot_mid: float | None = None,
        binance_spot_obi: float | None = None,
        max_age_seconds: float = 3.5,
        now_mono: float | None = None,
    ) -> CompositeBookSnapshot:
        """Compute DeTrade-aligned composite mid, depth-weighted OBI, venue agreement & futures lead."""
        norm_pair = pair.strip().upper().replace('-', '/')
        now_m = time.monotonic() if now_mono is None else now_mono

        fresh: list[tuple[str, float, float]] = []
        if (
            binance_spot_mid is not None
            and math.isfinite(binance_spot_mid)
            and binance_spot_mid > 0
            and binance_spot_obi is not None
            and math.isfinite(binance_spot_obi)
        ):
            fresh.append(('binance_spot', float(binance_spot_mid), max(-1.0, min(1.0, float(binance_spot_obi)))))

        for (p, venue), st in list(self._books.items()):
            if p != norm_pair or venue == 'binance_spot':
                continue
            if 0.0 <= (now_m - st.updated_monotonic) <= max_age_seconds:
                fresh.append((venue, st.mid, st.obi))

        if not fresh:
            return CompositeBookSnapshot(
                pair=norm_pair,
                composite_mid=None,
                composite_obi=0.0,
                futures_mid=None,
                spot_mid=None,
                futures_lead_bps=0.0,
                venue_agreement=0.0,
                fresh_venue_count=0,
                total_venue_count=len(_VENUE_WEIGHTS),
                fresh_venues=(),
                per_venue_obi={},
            )

        # DeTrade Step 3 outlier filter: strip venues >10% away from median mid
        med_mid = median(m for _, m, _ in fresh)
        clean = [(v, m, o) for v, m, o in fresh if med_mid > 0 and abs(m - med_mid) / med_mid <= 0.10]
        if not clean:
            clean = fresh

        w_sum = 0.0
        mid_num = 0.0
        obi_num = 0.0
        fut_mids: list[float] = []
        spot_mids: list[float] = []
        per_venue_obi: dict[str, float] = {}
        for v, m, o in clean:
            w = _VENUE_WEIGHTS.get(v, 0.10)
            w_sum += w
            mid_num += w * m
            obi_num += w * o
            per_venue_obi[v] = round(o, 4)
            if v in _FUTURES_VENUES:
                fut_mids.append(m)
            elif v in _SPOT_VENUES:
                spot_mids.append(m)

        comp_mid = mid_num / w_sum if w_sum > 0 else med_mid
        comp_obi = max(-1.0, min(1.0, obi_num / w_sum)) if w_sum > 0 else 0.0
        fut_mid = median(fut_mids) if fut_mids else None
        spot_mid = median(spot_mids) if spot_mids else None

        # Venue directional agreement: fraction of fresh books agreeing with composite OBI sign
        if abs(comp_obi) >= 0.04:
            sign = 1.0 if comp_obi > 0 else -1.0
            aligned = sum(1 for _, _, o in clean if o * sign >= 0.05)
            agreement = aligned / len(clean)
        else:
            agreement = 0.0

        # Telescoping 3s futures-vs-spot return lead (only when BOTH series have full 3s coverage)
        futures_lead_bps = 0.0
        if fut_mid is not None and spot_mid is not None and spot_mid > 0:
            t_prev = now_m - 3.0
            f_prev = self._history_price_at(self._fut_history.get(norm_pair, deque()), t_prev)
            s_prev = self._history_price_at(self._spot_history.get(norm_pair, deque()), t_prev)
            if f_prev and s_prev and f_prev > 0 and s_prev > 0:
                f_ret = (fut_mid - f_prev) / f_prev * 10000.0
                s_ret = (spot_mid - s_prev) / s_prev * 10000.0
                futures_lead_bps = round(f_ret - s_ret, 3)

        return CompositeBookSnapshot(
            pair=norm_pair,
            composite_mid=comp_mid,
            composite_obi=round(comp_obi, 4),
            futures_mid=fut_mid,
            spot_mid=spot_mid,
            futures_lead_bps=futures_lead_bps,
            venue_agreement=round(agreement, 3),
            fresh_venue_count=len(clean),
            total_venue_count=len(_VENUE_WEIGHTS),
            fresh_venues=tuple(v for v, _, _ in clean),
            per_venue_obi=per_venue_obi,
        )

    def clear(self) -> None:
        self._books.clear()
        for q in self._fut_history.values():
            q.clear()
        for q in self._spot_history.values():
            q.clear()
        self._last_fut_bucket.clear()
        self._last_spot_bucket.clear()

    async def start(self) -> None:
        if not getattr(settings, 'composite_feeds_enabled', True):
            return
        if self._tasks and any(not t.done() for t in self._tasks):
            return
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._run_binance_futures(), name='comp-binance-fut'),
            asyncio.create_task(self._run_okx(), name='comp-okx'),
            asyncio.create_task(self._run_bybit('spot'), name='comp-bybit-spot'),
            asyncio.create_task(self._run_bybit('linear'), name='comp-bybit-fut'),
        ]

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        for k in self._connected:
            self._connected[k] = False

    async def _run_binance_futures(self) -> None:
        url = 'wss://fstream.binance.com/stream?streams=btcusdt@depth5@100ms/solusdt@depth5@100ms'
        backoff = 2.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=15, close_timeout=2) as ws:
                    self._connected['binance_fut'] = True
                    self._last_errors['binance_fut'] = None
                    backoff = 2.0
                    async for raw in ws:
                        if self._stop.is_set():
                            return
                        msg = json.loads(raw)
                        data = msg.get('data') if isinstance(msg, dict) else None
                        if not isinstance(data, dict):
                            continue
                        sym = str(data.get('s') or '').upper()
                        if not sym:
                            stream = str(msg.get('stream') or '')
                            sym = stream.split('@', 1)[0].upper()
                        pair = _BINANCE_FUT_MAP.get(sym)
                        if not pair:
                            continue
                        bids = [(float(p), float(q)) for p, q in (data.get('b') or [])[:5]]
                        asks = [(float(p), float(q)) for p, q in (data.get('a') or [])[:5]]
                        self.record_venue_book('binance_fut', pair, bids, asks)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected['binance_fut'] = False
                self._last_errors['binance_fut'] = type(exc).__name__
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 30.0)
            finally:
                self._connected['binance_fut'] = False

    async def _run_okx(self) -> None:
        url = 'wss://ws.okx.com:8443/ws/v5/public'
        sub = {
            'op': 'subscribe',
            'args': [
                {'channel': 'books5', 'instId': 'BTC-USDT'},
                {'channel': 'books5', 'instId': 'SOL-USDT'},
                {'channel': 'books5', 'instId': 'BTC-USDT-SWAP'},
                {'channel': 'books5', 'instId': 'SOL-USDT-SWAP'},
            ],
        }
        backoff = 2.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=15, close_timeout=2) as ws:
                    await ws.send(json.dumps(sub))
                    self._connected['okx'] = True
                    self._last_errors['okx'] = None
                    backoff = 2.0
                    async for raw in ws:
                        if self._stop.is_set():
                            return
                        if raw == 'pong':
                            continue
                        msg = json.loads(raw)
                        if not isinstance(msg, dict) or 'data' not in msg:
                            continue
                        arg = msg.get('arg') or {}
                        inst = str(arg.get('instId') or '').upper()
                        if inst in _OKX_SPOT_MAP:
                            pair, venue = _OKX_SPOT_MAP[inst], 'okx_spot'
                        elif inst in _OKX_SWAP_MAP:
                            pair, venue = _OKX_SWAP_MAP[inst], 'okx_swap'
                        else:
                            continue
                        items = msg.get('data') or []
                        if not items or not isinstance(items[0], dict):
                            continue
                        book = items[0]
                        bids = [(float(lvl[0]), float(lvl[1])) for lvl in (book.get('bids') or [])[:5]]
                        asks = [(float(lvl[0]), float(lvl[1])) for lvl in (book.get('asks') or [])[:5]]
                        self.record_venue_book(venue, pair, bids, asks)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected['okx'] = False
                self._last_errors['okx'] = type(exc).__name__
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 30.0)
            finally:
                self._connected['okx'] = False

    async def _run_bybit(self, category: str) -> None:
        key = 'bybit_spot' if category == 'spot' else 'bybit_fut'
        url = f'wss://stream.bybit.com/v5/public/{category}'
        sub = {'op': 'subscribe', 'args': ['orderbook.1.BTCUSDT', 'orderbook.1.SOLUSDT']}
        backoff = 2.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(url, ping_interval=None, close_timeout=2) as ws:
                    await ws.send(json.dumps(sub))
                    self._connected[key] = True
                    self._last_errors[key] = None
                    backoff = 2.0

                    async def _ping_loop() -> None:
                        while not self._stop.is_set():
                            await asyncio.sleep(18.0)
                            await ws.send('{"op":"ping"}')

                    pinger = asyncio.create_task(_ping_loop())
                    try:
                        while not self._stop.is_set():
                            raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                            msg = json.loads(raw)
                            if not isinstance(msg, dict) or not str(msg.get('topic') or '').startswith('orderbook.'):
                                continue
                            data = msg.get('data')
                            if not isinstance(data, dict):
                                continue
                            sym = str(data.get('s') or '').upper()
                            pair = _BYBIT_MAP.get(sym)
                            if not pair:
                                continue
                            raw_b = data.get('b') or []
                            raw_a = data.get('a') or []
                            # Bybit orderbook.1 deltas may omit unchanged side; fall back to last known side
                            prev = self._books.get((pair, key))
                            bids = [(float(lvl[0]), float(lvl[1])) for lvl in raw_b if float(lvl[1]) > 0]
                            asks = [(float(lvl[0]), float(lvl[1])) for lvl in raw_a if float(lvl[1]) > 0]
                            if not bids and prev is not None and prev.best_bid_qty > 0:
                                bids = [(prev.best_bid, prev.best_bid_qty)]
                            if not asks and prev is not None and prev.best_ask_qty > 0:
                                asks = [(prev.best_ask, prev.best_ask_qty)]
                            if bids and asks:
                                self.record_venue_book(key, pair, bids, asks)
                    finally:
                        pinger.cancel()
                        try:
                            await pinger
                        except asyncio.CancelledError:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected[key] = False
                self._last_errors[key] = type(exc).__name__
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 30.0)
            finally:
                self._connected[key] = False

    def status_summary(self) -> dict[str, Any]:
        now_m = time.monotonic()
        pairs_info: dict[str, Any] = {}
        for pair in ('BTC/USD', 'SOL/USD'):
            venues_fresh = {}
            for venue in ('binance_fut', 'okx_spot', 'okx_swap', 'bybit_spot', 'bybit_fut'):
                st = self._books.get((pair, venue))
                if st is not None:
                    age = round(now_m - st.updated_monotonic, 2)
                    venues_fresh[venue] = {'fresh': age <= 3.5, 'age_s': age, 'obi': round(st.obi, 3)}
                else:
                    venues_fresh[venue] = {'fresh': False, 'age_s': None, 'obi': None}
            pairs_info[pair] = venues_fresh
        return {
            'enabled': getattr(settings, 'composite_feeds_enabled', True),
            'connected': dict(self._connected),
            'errors': dict(self._last_errors),
            'pairs': pairs_info,
        }


composite_orderbook_service = CompositeOrderBookService()
