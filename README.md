# BC.GAME AI — Classic High Low (Zero Spread)

Telegram AI signal scanner built exclusively for **BC.GAME Classic High Low** (`BC_HIGH_LOW`, `type=1`, Zero Spread, `https://bc.game/trading`).

## Supported Pairs & Timers
- **BTC/USD** — live-synced every 15s from DeTrade `type=1` (typically `30s`, `1m`, `2m`; default pair)
- **SOL/USD** — live-synced every 15s from DeTrade `type=1` (typically `30s`, `1m`, plus `15s` whenever BC.GAME enables it; `5s` excluded as a human-latency trap)

Timers paying under `+75%` are skipped automatically (`1m +75%` is extreme-edge only), and any timer BC.GAME removes mid-session is purged immediately on the next live sync.

Low-payout altcoins (`+15%–+65%`) and synthetic `STONKS/USD` are excluded. Users default to `BTC/USD` and can switch anytime via `🪙 Switch Pair`, with **unlimited scans** (`SIGNAL_USER_COOLDOWN_SECONDS=0`).

## Active Engine (`HIGH_LOW_V1`)
- **6 Live L5 Exchange Order Books**: Streams **Binance Spot**, **Binance USDT-M Futures**, **OKX Spot**, **OKX USDT-M Swap** (with live `ctVal` contract-size normalization), **Bybit Spot**, and **Bybit Linear Perpetual** (`orderbook.50` top-5 local books) alongside **DeTrade's 500ms Composite Index**. Uses exponential depth weighting, `$1M` per-level notional cap, crossed-book rejection, and `>10%` outlier filtering.
- **Uncontaminated Spoof & Regime Guards**: Evaluates Binance Spot strictly against the 5 external exchange books to veto single-exchange spoof walls, blocks low-payout traps (`<75%`), enforces real `allowTradeTime` `Market Closed` protection, and detects freshly frozen markets (`DEAD_FLAT` tie guard).
- **Two-Stage Calm Entries (`👀 GET READY → 🟢 ENTER`)**: Emits a live Stage-1 heads-up as an exhaustion reversal, 3m macro turn, range-extreme snapback, or anti-chase order-book launch matures, then updates to a confirmed entry card with a `4s–10s` human-friendly window.

## DeTrade 7-Day Token (`/set_token`)
- **Full WS Sync**: Sending `/set_token <token>` connects the authenticated DeTrade WebSocket (`wss://websocket.detrade.com/ws`), streaming 500ms index ticks and live `type=1` payouts (`/binaryOrder/odds/change/subscribe`).
- **Owner Commands**: `/hl_status` (live sockets, books & open/closed status), `/preflight`, `/admin`, `/set_token`, `/approve`, `/suspend`, `/restore`, `/broadcast`.
- **Automatic Fallback**: If the 7-day token expires, the bot alerts the owner and continues syncing via DeTrade's public Composite Index REST endpoint + all 6 exchange order books.
