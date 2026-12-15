from abc import ABC, abstractmethod


class Broker(ABC):
    name = "base"

    @abstractmethod
    async def place_order(self, inst: dict, side: str, qty: int, ref_price: float, tag: str = "") -> dict:
        """inst: {dhan_security_id, dhan_segment, kite_symbol, kite_exchange}. side: BUY|SELL. MARKET/INTRADAY."""
