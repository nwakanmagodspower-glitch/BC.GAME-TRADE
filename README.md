# BCGAME TRADE — High/Low Spread AI

Telegram AI signal scanner built exclusively for **BC.GAME Crypto High/Low Spread** (`BC_HIGH_LOW_SPREAD`, `https://bc.game/trading/spread`).

## Supported Pairs & Timers
- **BTC/USD** (`30s` / `60s` — Default Chart)
- **XRP/USD** (`15s` / `30s` — Tightest Spread Edge)
- **SOL/USD** (`15s` / `30s` — Fast Liquidity)
- **DOGE/USD** (`15s` / `30s` — Up to `+120%` Payout)

Users default to `BTC/USD` and can switch their locked chart pair anytime via `🪙 Switch Pair`, with **unlimited concurrent scans** (`SIGNAL_USER_COOLDOWN_SECONDS=0`).

## Active Engine (`SPREAD_BREAKOUT_V1`)
- Combines real-time **Binance Spot** WebSocket streams (`bookTicker`, `trade`, `depth5@100ms`, `1m` candles) with **DeTrade's 500ms Composite Index** and forming 5-second bars.
- Scores cross-exchange Binance lead-lag over DeTrade, L5 order-book imbalance, trade-flow aggression, anti-snapback exhaustion reversals, and dynamic **Spread Clearance (`Expected Move / Live Spread >= 1.15x`)**.
- Outputs actionable `🟢 UP` or `🔴 DOWN` signals with exact **Timer (`15s` / `30s`)**, **Spread to Beat**, **Target Price**, and **Payout %**, or `NO TRADE` when spread/chop protection activates.

## DeTrade Token Role (Optional Boost)
- **Without `/set_token`**: The bot runs 24/7 uninterrupted using live Binance Spot WebSockets + DeTrade's public Composite Index REST feed + calibrated baseline Spreads.
- **With `/set_token`**: Unlocks sub-second DeTrade WebSocket streaming (`/kline/<SYM>/ticker/subscribe`) and live dynamic Spread/Odds updates (`/binarySpreadOrder/odds/change/subscribe`).
