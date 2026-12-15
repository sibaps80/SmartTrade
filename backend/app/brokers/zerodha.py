import hashlib
import httpx
from .base import Broker

BASE = "https://api.kite.trade"


def login_url(api_key: str) -> str:
    return f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"


async def create_session(api_key: str, api_secret: str, request_token: str) -> str:
    checksum = hashlib.sha256((api_key + request_token + api_secret).encode()).hexdigest()
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{BASE}/session/token", headers={"X-Kite-Version": "3"},
                         data={"api_key": api_key, "request_token": request_token, "checksum": checksum})
    if r.status_code >= 300:
        raise RuntimeError(f"Kite session failed: {r.text}")
    return r.json()["data"]["access_token"]


class KiteBroker(Broker):
    name = "zerodha"

    def __init__(self, api_key: str, access_token: str):
        self.api_key, self.access_token = api_key, access_token

    async def place_order(self, inst, side, qty, ref_price, tag=""):
        if not inst.get("kite_symbol"):
            raise RuntimeError("No Kite trading symbol configured for this instrument")
        data = {"tradingsymbol": inst["kite_symbol"], "exchange": inst.get("kite_exchange", "NFO"), "transaction_type": side,
                "quantity": int(qty), "product": "MIS", "order_type": "MARKET", "validity": "DAY", "tag": tag[:20]}
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{BASE}/orders/regular", data=data,
                             headers={"X-Kite-Version": "3", "Authorization": f"token {self.api_key}:{self.access_token}"})
        if r.status_code >= 300:
            raise RuntimeError(f"Kite order rejected: {r.status_code} {r.text}")
        return {"broker": "zerodha", "order_id": r.json()["data"]["order_id"], "status": "SUBMITTED", "price": ref_price, "qty": qty, "side": side}
