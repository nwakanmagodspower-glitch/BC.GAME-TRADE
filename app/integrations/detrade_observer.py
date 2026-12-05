"""Read-only Classic High Low (type=1, Zero Spread) & 500ms Composite Index observer for DeTrade / BC.Game."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict, deque
from datetime import datetime, timezone
import json
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid
import zlib

import httpx
import websockets

from app.core.config import get_settings
from app.integrations.detrade_spread import (
    DETRADE_TO_GAME_MARKET,
    SUPPORTED_SPREAD_PAIRS,
    get_pair_spec,
    normalize_game_market,
    spread_odds_registry,
)
from app.integrations.detrade_token_provider import (
    DeTradeCredentials,
    DeTradeTokenProvider,
    detrade_token_provider,
)
from app.integrations.market_data.base import BookTicker, MarketTick
from app.integrations.market_data.five_second_bar import FiveSecondBarAggregator

settings = get_settings()
AUTH_FAILURE_CODES = {603, 3100}


class DeTradeObserver:
    """Classic High Low (type=1, Zero Spread) live payouts, sentiment & 500ms Composite Index listener."""

    def __init__(
        self,
        token_provider: DeTradeTokenProvider = detrade_token_provider,
        on_tick: Any = None,
        on_odds_change: Any = None,
    ) -> None:
        self.token_provider = token_provider
        self.on_tick = on_tick
        self.on_odds_change = on_odds_change
        self.bar_aggregators: dict[str, FiveSecondBarAggregator] = defaultdict(
            lambda: FiveSecondBarAggregator(max_bars=360)
        )
        self._recent_ticks: dict[str, deque[MarketTick]] = defaultdict(lambda: deque(maxlen=360))
        self.latest_ticks: dict[str, dict[str, Any]] = {}
        self.latest_tick: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.last_metadata_error: str | None = None
        self.connected: bool = False
        self._task: asyncio.Task | None = None
        self._public_refresh_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._probe_lock = asyncio.Lock()
        self._tick_event = asyncio.Event()
        self._force_credential_refresh = False
        self._last_tick_prices: dict[str, float] = {}
        self._last_tick_ts: dict[str, int] = {}
        self._tick_counter: int = 0
        self._last_expiry_alert_monotonic: float = 0.0

    @property
    def bar_aggregator(self) -> FiveSecondBarAggregator:
        return self.bar_aggregators['BTC-USD']

    @staticmethod
    def _browser_cid() -> str:
        return base64.b64encode(settings.detrade_user_agent.encode('utf-8')).decode('ascii')

    async def refresh_spread_metadata(self, token: str | None = None) -> int:
        """Fetch active High Low (type=1) symbol open/closed status (public) & live payouts (authenticated)."""
        game_type = int(getattr(settings, 'detrade_game_type', 1))
        headers = {
            'User-Agent': settings.detrade_user_agent,
            'Origin': 'https://bc.game',
            'Referer': 'https://bc.game/',
        }
        updated_odds = 0
        try:
            async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
                sym_resp = await client.get(f'https://api.detrade.com/api/transaction/symbol/list?type={game_type}')
                if sym_resp.status_code == 200:
                    for item in (sym_resp.json().get('data') or []):
                        if isinstance(item, dict) and item.get('symbol'):
                            # Track onlineStatus, orderStatus AND allowTradeTime so scheduled / volatility
                            # closures ("Market Closed — opens 00:00 UTC") are surfaced accurately!
                            spread_odds_registry.update_symbol_status(item)
                if token:
                    auth_headers = {
                        **headers,
                        'Authorization': token,
                        'Account-Type': '1',
                    }
                    # Query per supported symbol (matching BC.GAME web client's exact type=1 request)
                    for pair_key in SUPPORTED_SPREAD_PAIRS:
                        odds_resp = await client.get(
                            'https://api.detrade.com/api/transaction/symbol/odds/list',
                            params={'symbol': pair_key, 'type': str(game_type)},
                            headers=auth_headers,
                        )
                        if odds_resp.status_code == 200:
                            body = odds_resp.json()
                            if isinstance(body, dict) and body.get('code') in (0, None, '0'):
                                raw_items = body.get('data')
                                if isinstance(raw_items, list):
                                    updated_odds += spread_odds_registry.replace_pair_odds(
                                        pair_key,
                                        raw_items,
                                        source='LIVE_REST',
                                    )
            self.last_metadata_error = None
        except Exception as exc:
            self.last_metadata_error = f'{type(exc).__name__}: {exc}'
        return updated_odds

    async def bootstrap_history(
        self,
        detrade_symbol: str = 'BTC-USD',
        seconds: int = 120,
        timeout_seconds: float = 8.0,
    ) -> int:
        """Pre-warm or refresh a symbol's 5s bar aggregator from DeTrade's public historical ticker REST API."""
        url = f"{settings.detrade_kline_history_url}?symbol={detrade_symbol}&seconds={seconds}"
        headers = {
            'User-Agent': settings.detrade_user_agent,
            'Origin': 'https://detrade.com',
            'Referer': 'https://detrade.com/',
        }
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, headers=headers) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return 0
                payload = resp.json()
                ticks = payload.get('data') or []
                if not isinstance(ticks, list):
                    return 0
                ticks_sorted = sorted(ticks, key=lambda x: int(x.get('t', 0)))
                count = 0
                for item in ticks_sorted:
                    if await self._ingest_kline_tick(item, default_symbol=detrade_symbol, source='REST_BOOTSTRAP'):
                        count += 1
                return count
        except Exception:
            return 0

    async def bootstrap_all_pairs(self) -> int:
        total = 0
        await self.refresh_spread_metadata(token=None)
        for idx, spec in enumerate(SUPPORTED_SPREAD_PAIRS.values()):
            if idx > 0:
                await asyncio.sleep(0.4)
            total += await self.bootstrap_history(spec.detrade_symbol, seconds=120)
        return total

    async def _ingest_kline_tick(
        self,
        item: dict[str, Any],
        *,
        default_symbol: str = 'BTC-USD',
        source: str = 'WS_STREAM',
    ) -> bool:
        try:
            p = float(item['p'] if 'p' in item and 'c' in item and isinstance(item.get('p'), (str, float, int)) and 'o' not in item else item.get('c', item.get('p')))
            t = int(item['t'])
        except (KeyError, TypeError, ValueError):
            return False
        if p <= 0:
            return False
        sym = str(item.get('s') or default_symbol).upper()
        if sym not in DETRADE_TO_GAME_MARKET:
            return False

        game_market = DETRADE_TO_GAME_MARKET[sym]
        spec = get_pair_spec(game_market)

        prev_ts = self._last_tick_ts.get(sym, 0)
        if t < prev_ts:
            # Skip already-ingested historical ticks from overlapping REST windows
            return False
        if t == prev_ts and sym in self.latest_ticks:
            # Only refresh liveness while the underlying DeTrade server timestamp is still recent;
            # prevents a genuinely frozen feed during REST polling from masquerading as fresh forever.
            prev_entry = self.latest_ticks[sym]
            prev_ev = prev_entry.get('event_time')
            now_check = datetime.now(timezone.utc)
            if isinstance(prev_ev, datetime) and (now_check - prev_ev).total_seconds() <= 3.0:
                prev_entry['received_monotonic'] = time.monotonic()
                prev_entry['received_at'] = now_check
            return True

        self._last_tick_ts[sym] = t
        self._tick_counter += 1

        prev_p = self._last_tick_prices.get(sym)
        is_bm: bool | None = None
        if prev_p is not None:
            if p > prev_p:
                is_bm = False  # uptick
            elif p < prev_p:
                is_bm = True   # downtick

        self.bar_aggregators[sym].add_synthetic_tick(
            price=p,
            timestamp_ms=t,
            is_buyer=(not is_bm) if is_bm is not None else None,
        )
        self._last_tick_prices[sym] = p

        now_utc = datetime.now(timezone.utc)
        ts = (float(t) / 1000.0) if t > 1e11 else float(t)
        ev_time = datetime.fromtimestamp(ts, tz=timezone.utc) if ts > 0 else now_utc
        if ev_time > now_utc:
            ev_time = now_utc

        tick_obj = MarketTick(
            symbol=spec.binance_symbol,
            price=p,
            quantity=1.0,
            event_time=ev_time,
            provider='DETRADE_INDEX',
            is_buyer_maker=is_bm,
            tick_index=self._tick_counter,
            server_timestamp=t,
        )
        self._recent_ticks[sym].append(tick_obj)

        tick_dict = {
            'price': p,
            'timestamp_ms': t,
            'server_timestamp': t,
            'symbol': sym,
            'game_market': game_market,
            'binance_symbol': spec.binance_symbol,
            'tick_index': self._tick_counter,
            'received_monotonic': time.monotonic(),
            'received_at': now_utc,
            'event_time': ev_time,
            'source': source,
        }
        self.latest_ticks[sym] = tick_dict
        if sym == 'BTC-USD' or self.latest_tick is None:
            self.latest_tick = tick_dict
        self._tick_event.set()

        if self.on_tick is not None:
            try:
                res = self.on_tick(tick_dict)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        return True

    def get_index_snapshot(self, pair_or_symbol: str = 'BTC/USD', max_age_seconds: float = 6.0) -> Any:
        """Return DeTrade 500ms Composite Index snapshot (including forming 5s bar) for a Spread pair."""
        game_market = normalize_game_market(pair_or_symbol)
        spec = get_pair_spec(game_market)
        sym = spec.detrade_symbol
        tick_info = self.latest_ticks.get(sym)
        if tick_info is None:
            return None
        age = time.monotonic() - float(tick_info.get('received_monotonic', 0))
        if age < 0 or age > max_age_seconds:
            return None

        p = float(tick_info['price'])
        now_dt = datetime.now(timezone.utc)
        from app.services.market_data import MicrostructureSnapshot

        book = BookTicker(
            symbol=spec.binance_symbol,
            best_bid_price=p,
            best_bid_qty=10.0,
            best_ask_price=p,
            best_ask_qty=10.0,
            event_time=tick_info.get('event_time', tick_info.get('received_at', now_dt)),
            provider='DETRADE_INDEX',
        )
        agg = self.bar_aggregators[sym]
        bars = tuple(agg.get_bars_with_forming(limit=90))
        last_bar = bars[-1] if bars else agg.get_last_closed_bar()
        metrics = agg.get_metrics()
        ticks = tuple(self._recent_ticks[sym])
        return MicrostructureSnapshot(
            symbol=spec.binance_symbol,
            book_ticker=book,
            depth=None,
            recent_ticks=ticks,
            book_ticker_age_seconds=age,
            depth_age_seconds=None,
            is_fresh=True,
            last_5s_bar=last_bar,
            bars_5s=bars,
            bar_metrics_5s=metrics,
        )

    def get_synthetic_snapshot(self, symbol: str = 'BTCUSDT', max_age_seconds: float = 6.0) -> Any:
        return self.get_index_snapshot(symbol, max_age_seconds=max_age_seconds)

    async def start(self) -> None:
        if not settings.detrade_ws_enabled:
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        asyncio.create_task(self.bootstrap_all_pairs(), name='detrade-spread-bootstrap')
        self._task = asyncio.create_task(self._run(), name='detrade-spread-observer')
        self._public_refresh_task = asyncio.create_task(self._run_public_fallback_poller(), name='detrade-public-poller')

    async def stop(self) -> None:
        self._stop.set()
        for t in (self._task, self._public_refresh_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self.connected = False

    def _connection_url(self, credentials: DeTradeCredentials) -> str:
        parts = urlsplit(settings.detrade_ws_url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if settings.detrade_auth_mode.upper() == 'QUERY':
            query['token'] = credentials.token
            query['device'] = settings.detrade_device
            query['type'] = str(credentials.account_type)
            query['cid'] = self._browser_cid()
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

    def _authenticated_message(self, credentials: DeTradeCredentials, cmd: str, req: str | None = None) -> dict[str, Any]:
        msg: dict[str, Any] = {
            'cmd': cmd,
            'token': credentials.token,
            'cid': self._browser_cid(),
            'reqId': uuid.uuid4().hex[:21],
        }
        if req is not None:
            msg['req'] = req
        return msg

    @staticmethod
    def _encode_message(payload: dict[str, Any]) -> bytes:
        serialized = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
        return zlib.compress(serialized.encode('utf-8'))

    @staticmethod
    def _decode_frame(frame: str | bytes) -> Any:
        if isinstance(frame, str):
            return json.loads(frame)
        try:
            text = frame.decode('utf-8')
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS, zlib.MAX_WBITS | 16):
            try:
                decompressed = zlib.decompress(frame, wbits)
                return json.loads(decompressed.decode('utf-8'))
            except (zlib.error, UnicodeDecodeError, json.JSONDecodeError):
                continue
        raise ValueError('Unable to decode DeTrade WebSocket frame')

    @classmethod
    def _contains_auth_failure(cls, value: Any, depth: int = 0) -> bool:
        if depth > 8:
            return False
        if isinstance(value, dict):
            code = value.get('code') or value.get('status')
            if code in AUTH_FAILURE_CODES:
                return True
            msg = str(value.get('msg') or value.get('message') or '').lower()
            if 'token' in msg and ('expire' in msg or 'invalid' in msg or 'auth' in msg):
                return True
            return any(cls._contains_auth_failure(v, depth + 1) for v in value.values())
        if isinstance(value, list):
            return any(cls._contains_auth_failure(item, depth + 1) for item in value)
        return False

    @classmethod
    def _find_kline_items(cls, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, dict):
            return []
        cmd = str(value.get('cmd') or '')
        resp = value.get('resp') if 'resp' in value else value.get('data')
        if '/kline/' in cmd or resp is not None:
            if isinstance(resp, dict) and 'p' in resp and 't' in resp:
                return [resp]
            if isinstance(resp, list):
                return [x for x in resp if isinstance(x, dict) and 'p' in x and 't' in x]
        return []

    async def _consume(self, decoded: Any, *, _skip_auth_check: bool = False) -> bool:
        if not _skip_auth_check and self._contains_auth_failure(decoded):
            await self.token_provider.invalidate()
            self._force_credential_refresh = True
            self.last_error = 'DeTrade authorization expired or requires refresh.'
            await self.notify_owner_token_alert('auth_failure')
            return False

        if not isinstance(decoded, dict):
            return False

        cmd = str(decoded.get('cmd') or '')
        resp = decoded.get('resp') if 'resp' in decoded else decoded.get('data')
        handled = False

        # 1. Dynamic Classic High Low (type=1) odds updates
        if cmd == '/binaryOrder/odds/change':
            items = resp if isinstance(resp, list) else ([resp] if isinstance(resp, dict) else [])
            for item in items:
                if spread_odds_registry.update_odds_item(item, source='LIVE_WS'):
                    handled = True
                    if self.on_odds_change is not None:
                        try:
                            res = self.on_odds_change(item)
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:
                            pass
            return handled

        # 2. Live trader sentiment ratio
        if cmd == '/binaryOrder/upDownRatio' and isinstance(resp, list):
            for item in resp:
                if isinstance(item, dict) and item.get('symbol') is not None and item.get('upRatio') is not None:
                    try:
                        spread_odds_registry.update_sentiment(str(item['symbol']), float(item['upRatio']))
                        handled = True
                    except (TypeError, ValueError):
                        pass
            return handled

        # 3. 500ms Composite Index kline ticker frames
        for item in self._find_kline_items(decoded):
            if await self._ingest_kline_tick(item, source='WS_STREAM'):
                handled = True

        if handled:
            self.last_error = None
        return handled

    async def _heartbeat(self, ws: Any, credentials: DeTradeCredentials) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(settings.detrade_ping_interval_seconds)
            await ws.send(self._encode_message(self._authenticated_message(credentials, 'ping')))

    def _spread_subscription_messages(self, credentials: DeTradeCredentials) -> list[dict[str, Any]]:
        msgs = [
            self._authenticated_message(
                credentials,
                'subscribe',
                req=json.dumps({'subCmd': ['/kline/all/ticker']}, separators=(',', ':')),
            ),
            self._authenticated_message(credentials, '/binaryOrder/odds/change/subscribe'),
            self._authenticated_message(credentials, '/binaryOrder/upDownRatio/subscribe'),
        ]
        for spec in SUPPORTED_SPREAD_PAIRS.values():
            msgs.append(
                self._authenticated_message(credentials, f'/kline/{spec.detrade_symbol}/ticker/subscribe')
            )
        return msgs

    async def _session(self, credentials: DeTradeCredentials, *, first_frame_only: bool = False) -> dict[str, Any] | None:
        try:
            await self.refresh_spread_metadata(token=credentials.token)
            async with websockets.connect(
                self._connection_url(credentials),
                origin=settings.detrade_origin,
                additional_headers={'User-Agent': settings.detrade_user_agent},
                ping_interval=None,
                close_timeout=2,
                max_size=settings.detrade_max_frame_bytes,
                compression=None,
            ) as ws:
                self.connected = True
                for sub_msg in self._spread_subscription_messages(credentials):
                    await ws.send(self._encode_message(sub_msg))
                heartbeat = asyncio.create_task(self._heartbeat(ws, credentials))
                try:
                    while not self._stop.is_set():
                        try:
                            frame = await asyncio.wait_for(
                                ws.recv(),
                                timeout=settings.detrade_ping_timeout_seconds,
                            )
                        except TimeoutError:
                            self.last_error = 'DeTrade High Low feed timed out.'
                            return None
                        try:
                            decoded = self._decode_frame(frame)
                        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                            self.last_error = 'A DeTrade frame could not be decoded.'
                            continue
                        if self._contains_auth_failure(decoded):
                            await self.token_provider.invalidate()
                            self._force_credential_refresh = True
                            self.last_error = 'DeTrade authorization expired or requires refresh.'
                            await self.notify_owner_token_alert('auth_failure')
                            return None
                        if await self._consume(decoded, _skip_auth_check=True) and first_frame_only:
                            return self.latest_tick
                finally:
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except asyncio.CancelledError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:
            self.last_error = 'DeTrade connection failed.'
        finally:
            self.connected = False
        return self.latest_tick

    async def probe(self, timeout_seconds: float | None = None) -> dict[str, Any] | None:
        if not settings.detrade_ws_enabled:
            self.last_error = 'DeTrade observer is disabled.'
            return None
        if self.latest_tick and (time.monotonic() - float(self.latest_tick.get('received_monotonic', 0))) <= 5.0:
            return self.latest_tick
        timeout = timeout_seconds or settings.detrade_probe_timeout_seconds
        async with self._probe_lock:
            if self.latest_tick and (time.monotonic() - float(self.latest_tick.get('received_monotonic', 0))) <= 5.0:
                return self.latest_tick
            credentials = await self.token_provider.get_credentials()
            if credentials is None:
                await self.bootstrap_history('BTC-USD', seconds=30)
                return self.latest_tick
            try:
                return await asyncio.wait_for(
                    self._session(credentials, first_frame_only=True),
                    timeout=timeout,
                )
            except TimeoutError:
                self.last_error = 'DeTrade High Low probe timed out.'
                return self.latest_tick

    async def _run_public_fallback_poller(self) -> None:
        """Keep DeTrade Composite Index fresh when WS is disconnected AND refresh live High Low payouts/status every 15s."""
        last_odds_refresh = 0.0
        while not self._stop.is_set():
            try:
                now_m = time.monotonic()
                # Always keep live BC.GAME payouts, orderStatus & allowTradeTime fresh every 15s
                # even while WS is connected (DeTrade does not always push every market-closure transition).
                if (now_m - last_odds_refresh) >= 15.0:
                    last_odds_refresh = now_m
                    creds = await self.token_provider.get_credentials()
                    await self.refresh_spread_metadata(token=creds.token if creds else None)
                if not self.connected:
                    for spec in SUPPORTED_SPREAD_PAIRS.values():
                        if self._stop.is_set() or self.connected:
                            break
                        await self.bootstrap_history(spec.detrade_symbol, seconds=10, timeout_seconds=2.5)
                        await asyncio.sleep(0.35)
                await asyncio.sleep(1.5)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2.5)

    async def notify_owner_token_alert(self, reason: str = 'expired') -> None:
        """Send a rate-limited alert to the bot owner so Dual-Feed WS Sync stays active."""
        now = time.monotonic()
        if self._last_expiry_alert_monotonic and (now - self._last_expiry_alert_monotonic) < 21600:
            return
        self._last_expiry_alert_monotonic = now

        if not settings.owner_telegram_id or not settings.telegram_bot_token:
            return

        try:
            alert_text = (
                "⚠️ *BCGAME AI BOT — DeTrade Dual-Feed Sync Notice*\n\n"
                "The 7-day DeTrade WebSocket token is missing or has expired.\n"
                "The bot is currently running on fallback public REST + Multi-Exchange WebSockets, "
                "but *peak signal accuracy* (real-time 500ms DeTrade WS sync + live High Low Payouts) "
                "requires an active DeTrade token.\n\n"
                "👉 *To restore full Dual-Feed Sync:*\n"
                "Open `bc.game/trading` and send `/set_token <token>` in this chat."
            )
            url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(url, json={
                    "chat_id": settings.owner_telegram_id,
                    "text": alert_text,
                    "parse_mode": "Markdown",
                })
        except Exception:
            pass

    async def _run(self) -> None:
        backoff = max(1.0, settings.detrade_reconnect_seconds)
        while not self._stop.is_set():
            credentials = await self.token_provider.get_credentials(
                force_refresh=self._force_credential_refresh
            )
            if credentials is None:
                self.last_error = 'DeTrade WS token not set (using public REST fallback + Binance WS).'
                await self.notify_owner_token_alert('credentials_unavailable')
                await asyncio.sleep(min(backoff, 5.0))
                backoff = min(backoff * 1.7, settings.detrade_reconnect_max_seconds)
                continue
            self._force_credential_refresh = False
            tick = await self._session(credentials, first_frame_only=False)
            if self._stop.is_set():
                return
            if tick is not None:
                backoff = max(1.0, settings.detrade_reconnect_seconds)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.7, settings.detrade_reconnect_max_seconds)

    def status_summary(self) -> dict[str, Any]:
        pairs_status: dict[str, Any] = {}
        now_m = time.monotonic()
        for game_market, spec in SUPPORTED_SPREAD_PAIRS.items():
            tk = self.latest_ticks.get(spec.detrade_symbol)
            age_s = round(now_m - float(tk['received_monotonic']), 3) if tk else None
            pairs_status[game_market] = {
                'price': tk['price'] if tk else None,
                'age_seconds': age_s,
                'fresh': age_s is not None and age_s <= 6.0,
                'source': tk.get('source') if tk else None,
                'bars_count': len(self.bar_aggregators[spec.detrade_symbol].get_closed_bars()),
            }
        return {
            'enabled': settings.detrade_ws_enabled,
            'connected': self.connected,
            'last_error': self.last_error,
            'last_metadata_error': self.last_metadata_error,
            'pairs': pairs_status,
            'spread_odds': spread_odds_registry.snapshot_summary(),
        }


detrade_observer = DeTradeObserver()
