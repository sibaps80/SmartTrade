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
