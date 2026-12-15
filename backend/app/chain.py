"""Records the NIFTY / BANKNIFTY option chain (nearest expiry) once a minute during market hours.

Dhan allows one option chain request every 3 seconds, so requests are spaced out.
"""
import asyncio
import time
from datetime import datetime, timezone

import httpx

from . import db
from .brokers.dhan import BASE, headers

UNDERLYINGS = {"NIFTY": 13, "BANKNIFTY": 25}  # index security ids, segment IDX_I
GAP = 3.5


def ist(ts: float) -> datetime:
    return datetime.fromtimestamp(ts + 19800, timezone.utc)


def market_open(ts: float) -> bool:
    t = ist(ts)
    return t.weekday() < 5 and "09:15" <= t.strftime("%H:%M") <= "15:30"


def chain_rows(data: dict, ts: float, underlying: str, expiry: str) -> list[tuple]:
    """Dhan's 'data' object -> one row per strike and side that has open interest or volume."""
    spot, rows = data.get("last_price"), []
    for strike, sides in (data.get("oc") or {}).items():
        for side in ("ce", "pe"):
            o = sides.get(side)
            if not o or not (o.get("oi") or o.get("volume")):
                continue
            rows.append((underlying, ts, expiry, float(strike), side.upper(), spot, o.get("last_price"), o.get("oi"), o.get("previous_oi"),
                         o.get("volume"), o.get("implied_volatility"), (o.get("greeks") or {}).get("delta"),
                         o.get("top_bid_price"), o.get("top_ask_price"), o.get("top_bid_quantity"), o.get("top_ask_quantity")))
    return rows


class ChainRecorder:
    def __init__(self):
        self.task = None
        self.token = None
        self.detail = ""
        self.info = {u: {"underlying": u, "expiry": None, "snapshots": 0, "last": None} for u in UNDERLYINGS}

    def start(self, client_id: str, token: str):
        if self.task and not self.task.done() and token == self.token:
            return
        if self.task:
            self.task.cancel()
        self.token = token
        self.task = asyncio.create_task(self._run(client_id, token))

    def status(self) -> dict:
        return {"detail": self.detail, "underlyings": list(self.info.values())}

    async def _post(self, client: httpx.AsyncClient, path: str, body: dict):
        r = await client.post(f"{BASE}{path}", json=body)
        await asyncio.sleep(GAP)
        if r.status_code >= 300:
            raise RuntimeError(f"{path} {r.status_code} {r.text[:120]}")
        return r.json()["data"]

    async def snapshot(self, client: httpx.AsyncClient, underlying: str, scrip: int):
        key = {"UnderlyingScrip": scrip, "UnderlyingSeg": "IDX_I"}
        today = ist(time.time()).strftime("%Y-%m-%d")
        info = self.info[underlying]
        if not info["expiry"] or info["expiry"] < today:
            info["expiry"] = min(e for e in await self._post(client, "/optionchain/expirylist", key) if e >= today)
        data = await self._post(client, "/optionchain", {**key, "Expiry": info["expiry"]})
        ts = time.time()
        rows = chain_rows(data, ts, underlying, info["expiry"])
        if not rows:
            raise RuntimeError(f"empty option chain for {underlying}")
        await db.save_chain(rows)
        info["snapshots"] += 1
        info["last"] = ts

    async def _run(self, client_id: str, token: str):
        async with httpx.AsyncClient(timeout=20, headers={**headers(token), "client-id": client_id}) as client:
            while True:
                started = time.time()
                if market_open(started):
                    for u, scrip in UNDERLYINGS.items():
                        try:
                            await self.snapshot(client, u, scrip)
                            self.detail = ""
                        except Exception as e:  # noqa: BLE001  keep trying next minute
                            self.detail = f"{u}: {str(e).replace(token, '***')}"[:160] or type(e).__name__
                            print("option chain:", self.detail, flush=True)
                await asyncio.sleep(max(1, 60 - (time.time() - started)))
