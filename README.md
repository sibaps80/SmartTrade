# Smart Trader — Orderflow system (Dhan data, Dhan/Zerodha execution)

    docker compose up -d --build   # http://localhost:3000
    PAPER_TRADE=true by default

The UI is published on `127.0.0.1:3000` only. On a server, open it from your laptop through an SSH tunnel:

    ssh -i <key> -L 3000:localhost:3000 root@<server>     # then browse http://localhost:3000

The Dhan app's redirect URL must be `http://localhost:3000/api/auth/dhan/callback` for the Dhan login to come back through the tunnel.
Demo login is off by default (it needs no password); set `DEMO_LOGIN=on` in `.env` for local development only.

## Architecture
- `frontend/` Node/Express: serves the SPA, proxies `/api` and `/ws` to the backend.
- `backend/` Python/FastAPI:
  - `indicators/` shared EMA, Bollinger, RSI, ATR, VWAP, ADX
  - `orderflow/footprint.py` tick -> footprint bars (aggressor split via quote rule, tick-rule fallback), delta, CVD, POC, diagonal imbalances
  - `orderflow/signals.py` stacked imbalance + absorption rules, filtered by VWAP side, ADX, 20-level depth ratio
  - `engine.py` feed -> bars -> signals -> risk (entry window, max trades, max daily loss, cooldown, ATR stop/target, 15:15 squareoff) -> broker
  - `brokers/` paper (default), Dhan, Zerodha Kite — one interface
  - `feed/` Dhan Market Feed v2 + 20-level depth websockets; simulator for demo
  - `backtest/` candle strategies (EMA cross, BB reversion, BB breakout, VWAP trend) + parameter-grid runner
  - `db.py` MariaDB: candle cache and trade/event journal
- `db`: MariaDB 11.

## Decisions / caveats
- Orderflow has no backtest (per request); the Backtest page covers candle strategies on the shared indicators. Dhan history has no bid/ask split.
- "DEXT": no documentation known; orderflow is built from Dhan ticks + 20-depth. A different source only needs a new module in `feed/` emitting the same `trade`/`depth` events.
- Dhan binary packet layouts (`feed/dhan_feed.py`) follow DhanHQ v2 docs from memory and are unit-tested against synthetic packets only. **Verify against a live session before trusting.**
- Login uses Dhan client ID + access token (email/consent-flow login needs Dhan partner credentials, not implemented). Kite connects via api_key/secret + request_token in the Dashboard.
- Live mode: switch Mode to LIVE in Settings and type `LIVE`. Stops/targets are software-managed (market exit orders), not exchange SL orders: if the app dies with a live position it stays open.
- Sessions are in-memory and single-user; broker tokens vanish on backend restart. Not hardened for internet exposure; run locally or behind auth.
- Tests: `docker compose run --rm backend pytest -q`
