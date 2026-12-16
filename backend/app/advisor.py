"""Second opinion on auction signals from a small local model (Ollama).

Advisory only: it never places or blocks orders and never invents a trade. The strategy produces a signal;
the model answers BUY / SELL / HOLD for it. Same side as the signal = "confirm", anything else = "reject".
"""
import os
import time
from typing import Literal

import httpx
from pydantic import BaseModel, Field

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
ENABLED = os.environ.get("ADVISOR", "on").lower() != "off"


class TradeDecision(BaseModel):
    action: Literal["BUY", "SELL", "HOLD"]
    confidence: int = Field(ge=0, le=100)
    reasoning: str


SYSTEM = """You are a disciplined intraday orderflow execution analyst for NSE index futures and crude oil futures.
A rule-based strategy has proposed a trade. Confirm it only if the orderflow evidence supports it. Capital preservation comes first.

You receive: the setup, entry/stop/target, the day's value area (VAL, POC, VAH), and the last 5 five-minute candles with
delta (aggressive buys minus aggressive sells), delta% of volume, CVD (cumulative delta) and the number of imbalanced price rows.

RULES BY SETUP
1. "breakout from value": confirm the proposed side ONLY IF ALL apply:
   - the signal candle's delta has the trade's sign and |delta%| is at least 25;
   - CVD over the last 3 candles moves in the trade's direction;
   - the signal candle has at least 1 imbalanced row on the trade's side;
   - the previous candle does not show heavy delta against the trade.
2. "absorption at value edge" or "exhaustion at value edge": the candle's delta may be AGAINST the trade, that is the setup.
   Confirm ONLY IF ALL apply:
   - the candle closed back inside the value area, in the trade's direction;
   - the CVD is not still falling hard against the trade (BUY) or rising hard against it (SELL) over the last 3 candles;
   - the target (POC) is at least as far as the stop.
3. DEFAULT TO HOLD. If delta is weak, volume is thin or the evidence conflicts, answer HOLD. Never force a trade.

Answer with BUY, SELL or HOLD. Answer the proposed side only if confirmed, otherwise HOLD.
Keep reasoning under 15 words and name the exact trigger (for example: "Negative delta -44%, falling CVD, 1 sell imbalance below VAL")."""


def _hm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t + 19800))


def build_prompt(underlying: str, sig: dict, bars: list[dict]) -> str:
    side = "BUY" if sig["side"] > 0 else "SELL"
    rows = ["time  O  H  L  C  volume  delta  delta%  CVD  buyImb  sellImb"]
    for b in bars[-5:]:
        v = b["volume"] or 1
        rows.append(f"{_hm(b['t'])} {b['o']:g} {b['h']:g} {b['l']:g} {b['c']:g} {b['volume']:g} {b['delta']:g} "
                    f"{b['delta'] / v * 100:.0f}% {b['cvd']:g} {len(b['buy_imb'])} {len(b['sell_imb'])}")
    risk = abs(sig["entry"] - sig["stop"])
    reward = abs(sig["target"] - sig["entry"])
    return (f"Market: {underlying}\nProposed: {side} ({sig['setup']}) at {sig['entry']:g}, stop {sig['stop']:g}, "
            f"target {sig['target']:g} (reward/risk {reward / risk:.1f})\n"
            f"Value area: VAL {sig['val']:g}, POC {sig['poc']:g}, VAH {sig['vah']:g}; LTP {sig['entry']:g}\n"
            f"Depth ratio (bid/ask resting, 1 = balanced): {sig['depth'] if sig.get('depth') is not None else 'n/a'}\n"
            "Last candles, oldest first:\n" + "\n".join(rows))


def verdict(sig: dict, d: TradeDecision) -> str:
    return "confirm" if d.action == ("BUY" if sig["side"] > 0 else "SELL") else "reject"


async def ask(client: httpx.AsyncClient, underlying: str, sig: dict, bars: list[dict]) -> dict:
    """Raises on any failure (unreachable, model missing, malformed answer): the caller records no opinion."""
    t0 = time.time()
    r = await client.post(f"{OLLAMA_URL}/api/chat", json={
        "model": MODEL, "stream": False, "format": TradeDecision.model_json_schema(), "keep_alive": "30m",
        "options": {"temperature": 0, "num_ctx": 2048},
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": build_prompt(underlying, sig, bars)}],
    })
    r.raise_for_status()
    d = TradeDecision.model_validate_json(r.json()["message"]["content"])
    return {"action": d.action, "confidence": d.confidence, "reasoning": d.reasoning[:200].strip(),
            "verdict": verdict(sig, d), "model": MODEL, "ms": int((time.time() - t0) * 1000)}
