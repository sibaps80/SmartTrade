import time
from .base import Broker


class PaperBroker(Broker):
    name = "paper"

    def __init__(self, slippage: float = 0.0):
        self.slippage = slippage

    async def place_order(self, inst, side, qty, ref_price, tag=""):
        px = ref_price + (self.slippage if side == "BUY" else -self.slippage)
        return {"broker": "paper", "order_id": f"P{int(time.time() * 1000)}", "status": "FILLED", "price": px, "qty": qty, "side": side}
