import json
from urllib.parse import parse_qs, urlsplit
import zlib

import pytest

from app.integrations.detrade_observer import DeTradeObserver
from app.integrations.detrade_spread import spread_odds_registry
from app.integrations.detrade_token_provider import DeTradeCredentials


class FakeProvider:
    def __init__(self, token='secret', account_type=1):
        self.credentials = DeTradeCredentials(token=token, account_type=account_type) if token else None
        self.invalidated = False

    async def get_credentials(self, *, force_refresh=False):
        if self.invalidated and not force_refresh:
            return None
        return self.credentials

    async def invalidate(self):
        self.invalidated = True


def test_spread_subscriptions_and_ping_are_zlib_wrapped():
    observer = DeTradeObserver(FakeProvider())
    credentials = DeTradeCredentials(token='secret', account_type=1)
    subs = observer._spread_subscription_messages(credentials)
    cmds = [m['cmd'] for m in subs]
    assert 'subscribe' in cmds
    assert '/binaryOrder/odds/change/subscribe' in cmds
    assert '/binaryOrder/upDownRatio/subscribe' in cmds
    assert '/kline/SOL-USD/ticker/subscribe' in cmds
    assert '/kline/BTC-USD/ticker/subscribe' in cmds
    # Ensure legacy Up/Down 5s contest and Spread type=3 routes are NOT subscribed
    assert not any('/contest/' in c for c in cmds)
    assert '/binarySpreadOrder/odds/change/subscribe' not in cmds

    for msg in (*subs, observer._authenticated_message(credentials, 'ping')):
        encoded = observer._encode_message(msg)
        decoded = observer._decode_frame(encoded)
        assert decoded['cmd'] == msg['cmd']
        assert decoded['token'] == 'secret'
        assert zlib.decompress(encoded)


def test_connection_query_matches_verified_browser_shape():
    observer = DeTradeObserver(FakeProvider())
    credentials = DeTradeCredentials(token='secret-value', account_type=1)
    query = parse_qs(urlsplit(observer._connection_url(credentials)).query)
    assert query == {
        'token': ['secret-value'],
        'device': ['web-pc'],
        'type': ['1'],
        'cid': [observer._browser_cid()],
    }


def test_frame_decoder_accepts_plain_json_and_raw_deflate():
    payload = {'cmd': '/kline/BTC-USD/ticker', 'resp': {'s': 'BTC-USD', 'p': '61200.5', 't': 1796122000000}}
    serialized = json.dumps(payload).encode()
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = compressor.compress(serialized) + compressor.flush()
    assert DeTradeObserver._decode_frame(serialized) == payload
    assert DeTradeObserver._decode_frame(raw_deflate) == payload


@pytest.mark.asyncio
async def test_consume_spread_odds_change_and_kline_ticks():
    observer = DeTradeObserver(FakeProvider())
    odds_frame = {
        'cmd': '/binaryOrder/odds/change',
        'resp': {
            'id': 77,
            'symbol': 'SOL/USD',
            'type': 1,
            'time': 30,
            'spread': '0',
            'highOdds': 82,
            'lowOdds': 82,
            'status': True,
        },
    }
    assert await observer._consume(odds_frame) is True
    opts = spread_odds_registry.get_options_for_pair('SOL/USD')
    opt_30 = next(o for o in opts if o.delay_seconds == 30)
    assert opt_30.spread == 0.0
    assert opt_30.high_odds_pct == 82.0
    assert opt_30.source == 'LIVE_WS'

    kline_frame = {
        'cmd': '/kline/SOL-USD/ticker',
        'resp': {'s': 'SOL-USD', 'p': '68.4251', 'c': '0.012', 't': 1796122005000},
    }
    assert await observer._consume(kline_frame) is True
    snap = observer.get_index_snapshot('SOL/USD')
    assert snap is not None
    assert snap.book_ticker.mid_price == pytest.approx(68.4251)
    assert snap.book_ticker.event_time == snap.recent_ticks[-1].event_time
    assert len(snap.bars_5s) >= 1


@pytest.mark.asyncio
async def test_auth_failure_invalidates_credentials_and_rate_limits_alert():
    provider = FakeProvider(token='expired-jwt')
    observer = DeTradeObserver(provider)
    observer._last_expiry_alert_monotonic = 0.0

    res = await observer._consume({'code': 603, 'msg': 'token expired'})
    assert res is False
    assert provider.invalidated is True
    t1 = observer._last_expiry_alert_monotonic
    assert t1 > 0.0

    await observer.notify_owner_token_alert('repeat')
    assert observer._last_expiry_alert_monotonic == t1


@pytest.mark.asyncio
async def test_ingest_kline_tick_deduplicates_overlapping_rest_timestamps():
    observer = DeTradeObserver(FakeProvider())
    t1 = {'s': 'BTC-USD', 'p': '61200.0', 't': 1796122001000}
    t2 = {'s': 'BTC-USD', 'p': '61205.0', 't': 1796122001500}
    t1_old_dup = {'s': 'BTC-USD', 'p': '61200.0', 't': 1796122001000}
    t2_same_ts = {'s': 'BTC-USD', 'p': '61205.0', 't': 1796122001500}

    assert await observer._ingest_kline_tick(t1, source='REST_BOOTSTRAP') is True
    assert await observer._ingest_kline_tick(t2, source='REST_BOOTSTRAP') is True
    # Older timestamp from overlapping poll window is rejected
    assert await observer._ingest_kline_tick(t1_old_dup, source='REST_BOOTSTRAP') is False
    # Identical latest timestamp refreshes liveness without duplicating _recent_ticks
    assert await observer._ingest_kline_tick(t2_same_ts, source='REST_BOOTSTRAP') is True
    assert len(observer._recent_ticks['BTC-USD']) == 2


def test_symbol_status_tracks_real_market_closed_and_allow_trade_time():
    from datetime import datetime, timedelta, timezone
    from app.integrations.detrade_spread import SpreadOddsRegistry

    reg = SpreadOddsRegistry()
    now = datetime(2026, 12, 4, 21, 0, 0, tzinfo=timezone.utc)
    reopen_future = now + timedelta(hours=3)
    future_ms = int(reopen_future.timestamp() * 1000)

    # Real BC.GAME lock: onlineStatus=True, orderStatus=False, future allowTradeTime
    reg.update_symbol_status({
        'symbol': 'BTC/USD',
        'onlineStatus': True,
        'orderStatus': False,
        'allowTradeTime': future_ms,
    })
    assert reg.is_pair_online('BTC/USD', now=now) is False
    closed_msg = reg.format_closed_reason('BTC/USD', tz_offset_hours=1, tz_label='WAT', now=now)
    assert '01:00 WAT' in closed_msg and '00:00 UTC' in closed_msg and '3h 00m' in closed_msg

    # Cached odds response with legacy placeholder spread='10' does NOT unlock a closed market,
    # and zeroes out the legacy spread column on type=1 Classic High Low contracts.
    assert reg.update_odds_item(
        {'symbol': 'BTC/USD', 'type': 1, 'time': 30, 'spread': '10', 'highOdds': 85, 'lowOdds': 85, 'status': True},
        source='LIVE_REST',
    ) is True
    assert reg.is_pair_online('BTC/USD', now=now) is False
    cached_opts = reg.get_options_for_pair('BTC/USD', include_closed=True)
    assert next(o for o in cached_opts if o.delay_seconds == 30).spread == 0.0

    # Once reopen timestamp passes (or orderStatus flips True), BTC reopens automatically
    assert reg.is_pair_online('BTC/USD', now=reopen_future + timedelta(seconds=1)) is True
    reg.update_symbol_status({'symbol': 'BTC/USD', 'onlineStatus': True, 'orderStatus': True, 'allowTradeTime': None})
    assert reg.is_pair_online('BTC/USD', now=now) is True
    assert len(reg.get_options_for_pair('BTC/USD')) >= 2
