# BCGAME TRADE — High/Low Spread AI

Telegram AI signal scanner built exclusively for **BC.GAME Crypto High/Low Spread** (`BC_HIGH_LOW_SPREAD`, `https://bc.game/trading/spread`).

## Supported Pairs & Timers
- **BTC/USD** (`30s` / `60s` — Default Chart)
- **XRP/USD** (`15s` / `30s` — Tightest Spread Edge)
- **SOL/USD** (`15s` / `30s` — Fast Liquidity)
- **DOGE/USD** (`15s` / `30s` — Up to `+120%` Payout)

Users default to `BTC/USD` and can switch their locked chart pair anytime via `🪙 Switch Pair`, with **unlimited concurrent scans** (`SIGNAL_USER_COOLDOWN_SECONDS=0`).

## Active Engine (`SPREAD_BREAKOUT_V1`)
- **Dual-Feed Synchronization**: Synchronizes real-time **Binance Spot** WebSockets (`bookTicker`, `trade`, `depth5@100ms`, `1m` candles) with **DeTrade's 500ms Composite Index** to measure sub-second cross-exchange lead-lag and rolling-normalized basis dislocation.
- **Microstructure + Macro Confluence**: Combines L5 order-book depth imbalance, 2s/5s trade-flow acceleration, 10s wick-rejection defense, anti-snapback exhaustion reversals, and simultaneous 5s + 1m EMA/RSI alignment.
- **Probabilistic EV Timer Selection**: Ranks available contract durations (`15s`, `30s`, `60s`) by calibrated drift-diffusion Win Probability and Net Expected Value (`EV > 0`) against the live Spread barrier (`Expected Move / Spread >= 1.15x`).

## DeTrade 7-Day Token (`/set_token`)
- **Recommended for Peak Signal Quality**: Sending `/set_token <token>` connects the authenticated DeTrade WebSocket (`wss://websocket.detrade.com/ws`), enabling real-time 500ms index tick streaming alongside Binance WS plus live dynamic Spread & Payout updates (`/binarySpreadOrder/odds/change/subscribe`).
- **Automatic Zero-Downtime Fallback**: If the 7-day token expires before renewal, the bot notifies the owner and automatically maintains live syncing via DeTrade's public Composite Index REST endpoint + Binance WebSockets so users never experience downtime.
