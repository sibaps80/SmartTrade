"""Synthetic tick + depth feed for demo/testing without market access."""
import asyncio
import random
import time


async def run(emit, start_price: float = 24000.0, tick: float = 0.05, speed: float = 60.0, trades_per_sec: int = 40):
    """speed: how many x faster than real-time the clock runs (so 5m bars close in 5s at 60x)."""
    price, clock, bias = start_price, time.time(), 0.0
    while True:
        await asyncio.sleep(1 / trades_per_sec)
        clock += speed / trades_per_sec
        if random.random() < 0.02:
            bias = random.choice([-1, 0, 1]) * random.random()
        step = round(random.gauss(bias * 0.4, 1.2) / tick) * tick
        price = max(tick, price + step)
        spread = tick * 2
        bid, ask = round(price - spread / 2, 2), round(price + spread / 2, 2)
        bids = [(round(bid - i * tick, 2), random.randint(50, 900) * (1.5 if bias > 0.3 else 1)) for i in range(20)]
        asks = [(round(ask + i * tick, 2), random.randint(50, 900) * (1.5 if bias < -0.3 else 1)) for i in range(20)]
        await emit({"type": "depth", "bids": bids, "asks": asks})
        buy = random.random() < 0.5 + bias * 0.25
        px = ask if buy else bid
        await emit({"type": "trade", "ts": clock, "price": px, "qty": random.choice([25, 50, 75, 150, 300, 600]), "sim": True})
