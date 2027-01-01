import asyncio
import time

import httpx
from .base import Broker

BASE = "https://api.dhan.co/v2"


def headers(token: str) -> dict:
    return {"access-token": token, "Content-Type": "application/json", "Accept": "application/json"}


async def profile(token: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{BASE}/profile", headers=headers(token))
        r.raise_for_status()
        return r.json()


async def intraday_history(client_id: str, token: str, security_id: str, segment: str, instrument: str,
                           interval: int, from_dt: str, to_dt: str) -> dict:
    body = {"securityId": security_id, "exchangeSegment": segment, "instrument": instrument, "interval": str(interval),
            "fromDate": from_dt, "toDate": to_dt}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"{BASE}/charts/intraday", headers=headers(token), json=body)
        r.raise_for_status()
        return r.json()


async def daily_history(token: str, security_id: str, segment: str, instrument: str, from_day: str, to_day: str) -> dict:
    """Daily candles; to_day is not included, and Dhan has nothing for the current day."""
    body = {"securityId": security_id, "exchangeSegment": segment, "instrument": instrument, "expiryCode": 0, "fromDate": from_day, "toDate": to_day}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"{BASE}/charts/historical", headers=headers(token), json=body)
        r.raise_for_status()
        return r.json()


class DhanBroker(Broker):
    name = "dhan"

    def __init__(self, client_id: str, token: str):
        self.client_id, self.token = client_id, token

    async def place_order(self, inst, side, qty, ref_price, tag=""):
        body = {"dhanClientId": self.client_id, "correlationId": tag[:25], "transactionType": side,
                "exchangeSegment": inst["dhan_segment"], "productType": "INTRADAY", "orderType": "MARKET",
                "validity": "DAY", "securityId": str(inst["dhan_security_id"]), "quantity": int(qty), "price": 0}
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{BASE}/orders", headers=headers(self.token), json=body)
        if r.status_code >= 300:
            raise RuntimeError(f"Dhan order rejected: {r.status_code} {r.text}")
        d = r.json()
        return {"broker": "dhan", "order_id": d.get("orderId"), "status": d.get("orderStatus", "SUBMITTED"), "price": ref_price, "qty": qty, "side": side}


AUTH = "https://auth.dhan.co"


async def generate_consent(app_id: str, app_secret: str, client_id: str) -> str:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{AUTH}/app/generate-consent", params={"client_id": client_id},
                         headers={"app_id": app_id, "app_secret": app_secret})
    if r.status_code >= 300:
        raise RuntimeError(f"Dhan consent failed: {r.status_code} {r.text}")
    return r.json()["consentAppId"]


def consent_login_url(consent_app_id: str) -> str:
    return f"{AUTH}/login/consentApp-login?consentAppId={consent_app_id}"


async def consume_consent(app_id: str, app_secret: str, token_id: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{AUTH}/app/consumeApp-consent", params={"tokenId": token_id},
                        headers={"app_id": app_id, "app_secret": app_secret})
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {}
    if r.status_code != 200 or not isinstance(body, dict) or not body.get("accessToken"):
        detail = body.get("message") or body.get("errorMessage") or body.get("status") if isinstance(body, dict) else None
        # keys only, never values: the body may contain tokens
        print(f"Dhan consume failed: HTTP {r.status_code}, detail={detail!r}, keys={list(body)[:8] if isinstance(body, dict) else type(body)}", flush=True)
        raise RuntimeError(f"Dhan did not complete the login ({detail or 'HTTP %s' % r.status_code}). Start again; each login link works once.")
    return body  # dhanClientId, accessToken, expiryTime, ...


# ---------------- option trades: prices and orders ----------------
QUOTE_GAP = 1.1          # seconds between quote requests (Dhan allows about one a second; faster ones get a 429)
_quote_lock = asyncio.Lock()
_last_quote = 0.0


async def ltp(client_id: str, token: str, pairs) -> dict:
    """{(segment, security_id): last price} for a set of (segment, security_id). Dhan allows about one quote request a second."""
    body: dict = {}
    for seg, sid in pairs:
        body.setdefault(seg, []).append(int(sid))
    global _last_quote
    async with _quote_lock:   # one at a time, at least QUOTE_GAP apart: an entry asks for the index price and then the option price straight after it
        await asyncio.sleep(max(0.0, _last_quote + QUOTE_GAP - time.monotonic()))
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post(f"{BASE}/marketfeed/ltp", headers={**headers(token), "client-id": client_id}, json=body)
        finally:
            _last_quote = time.monotonic()
    if r.status_code >= 300:
        raise RuntimeError(f"quote {r.status_code} {r.text[:100]}")
    out = {}
    for seg, items in (r.json().get("data") or {}).items():
        for sid, q in items.items():
            if q.get("last_price"):
                out[(seg, str(sid))] = float(q["last_price"])
    return out


async def day_quotes(client_id: str, token: str, segment: str, sids: list[str]) -> dict:
    """Security id -> its latest quote (last_price, last_trade_time, ohlc of the day), up to 1000 in one request. Shares the quote limit with ltp."""
    global _last_quote
    async with _quote_lock:
        await asyncio.sleep(max(0.0, _last_quote + QUOTE_GAP - time.monotonic()))
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{BASE}/marketfeed/quote", headers={**headers(token), "client-id": client_id}, json={segment: [int(x) for x in sids]})
        finally:
            _last_quote = time.monotonic()
    r.raise_for_status()
    return (r.json().get("data") or {}).get(segment) or {}


async def place(client_id: str, token: str, seg: str, sid: str, side: str, qty: int, otype: str, price: float = 0.0, trigger: float = 0.0, tag: str = "") -> str:
    """One INTRADAY order; otype LIMIT | MARKET | STOP_LOSS_MARKET. Returns the order id."""
    body = {"dhanClientId": client_id, "correlationId": tag[:25], "transactionType": side, "exchangeSegment": seg, "productType": "INTRADAY",
            "orderType": otype, "validity": "DAY", "securityId": str(sid), "quantity": int(qty), "price": price if otype == "LIMIT" else 0,
            "triggerPrice": trigger if otype.startswith("STOP") else 0}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{BASE}/orders", headers=headers(token), json=body)
    if r.status_code >= 300:
        raise RuntimeError(f"order rejected: {r.status_code} {r.text[:150]}")
    return str(r.json()["orderId"])


async def order_status(client_id: str, token: str, order_id: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{BASE}/orders/{order_id}", headers=headers(token))
    if r.status_code >= 300:
        raise RuntimeError(f"order status {r.status_code} {r.text[:100]}")
    d = r.json()
    d = d[0] if isinstance(d, list) and d else d
    return {"status": str(d.get("orderStatus", "")).upper(), "avg": float(d.get("averageTradedPrice") or 0), "qty": int(d.get("filledQty") or d.get("tradedQuantity") or 0)}


async def cancel(client_id: str, token: str, order_id: str):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.delete(f"{BASE}/orders/{order_id}", headers=headers(token))
    if r.status_code >= 300:
        raise RuntimeError(f"cancel {r.status_code} {r.text[:100]}")
