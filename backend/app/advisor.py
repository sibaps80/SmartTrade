"""Second opinion on auction signals from a small local model (Ollama).

Advisory only: it never places or blocks orders and never invents a trade. The strategy produces a signal;
the rules are measured in code and decide the verdict ("confirm" / "reject"). The model answers BUY / SELL / HOLD for the same
facts as a second opinion and explains it in a sentence; when its answer disagrees with the rules, the page shows a warning mark.
(A 3B model confirmed signals whose rules had FAILED, so it is not allowed to decide.)
"""
import os
import time
from typing import Literal

import httpx
from pydantic import BaseModel

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
ENABLED = os.environ.get("ADVISOR", "on").lower() != "off"


class TradeDecision(BaseModel):
    action: Literal["BUY", "SELL", "HOLD"]
    reasoning: str


SYSTEM = """You are a strict orderflow trade checker for NSE index futures and crude oil futures.
A rule-based strategy proposed a trade. Below it, every rule has already been measured and marked PASS or FAIL.
Do not recalculate anything and do not use outside knowledge.

DECISION:
- If every rule line is PASS, answer the proposed side (BUY or SELL).
- If any rule line is FAIL, answer HOLD.
Reasoning: one short sentence, at most 15 words, with the key numbers. If a rule failed, start with that rule. Use only numbers that appear below."""


def _hm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t + 19800))


def rule_checks(sig: dict, bars: list[dict]) -> list[tuple[str, bool, str]]:
    """The rules for the signal's setup, each measured on the last candles: (name, passed, the numbers)."""
    side, b = sig["side"], bars[-1]
    word = "BUY" if side > 0 else "SELL"
    delta_pct = b["delta"] / (b["volume"] or 1) * 100
    base = bars[-4] if len(bars) >= 4 else bars[0]
    cvd_move = b["cvd"] - base["cvd"]
    avg_vol = sum(x["volume"] for x in bars[-4:]) / len(bars[-4:])
    risk, reward = abs(sig["entry"] - sig["stop"]), abs(sig["target"] - sig["entry"])
    if sig["setup"] == "breakout from value":
        imb = len(b["buy_imb"] if side > 0 else b["sell_imb"])
        prev = bars[-2] if len(bars) > 1 else None
        prev_pct = prev["delta"] / (prev["volume"] or 1) * 100 if prev else 0
        return [
            (f"signal candle delta supports {word} and is at least 25% of its volume", delta_pct * side >= 25, f"delta {delta_pct:+.0f}% of volume"),
            (f"CVD over the last 3 candles moves in the {word} direction", cvd_move * side > 0, f"CVD change {cvd_move:+,.0f}"),
            (f"at least 1 imbalanced row on the {word} side", imb >= 1, f"{imb} imbalanced rows"),
            ("previous candle shows no heavy delta against the trade", prev_pct * side > -25, f"previous candle delta {prev_pct:+.0f}%"),
        ]
    inside = sig["val"] <= sig["entry"] <= sig["vah"]
    return [  # absorption / exhaustion at a value edge: delta against the trade is expected
        ("candle closed back inside the value area", inside, f"close {sig['entry']:g}, value {sig['val']:g}-{sig['vah']:g}"),
        (f"CVD is not falling hard against the {word} over the last 3 candles", cvd_move * side > -0.5 * avg_vol, f"CVD change {cvd_move:+,.0f}, average candle volume {avg_vol:,.0f}"),
        ("target is at least as far as the stop", reward >= risk, f"reward/risk {reward / risk:.1f}"),
    ]


def build_prompt(underlying: str, sig: dict, bars: list[dict]) -> str:
    word = "BUY" if sig["side"] > 0 else "SELL"
    lines = [f"{'PASS' if ok else 'FAIL'}: {name} ({detail})" for name, ok, detail in rule_checks(sig, bars)]
    return (f"Market: {underlying}\nProposed: {word} ({sig['setup']}) at {sig['entry']:g}, stop {sig['stop']:g}, target {sig['target']:g}\n"
            "Rules:\n" + "\n".join(lines))


def rule_verdict(sig: dict, bars: list[dict]) -> str:
    return "confirm" if all(ok for _, ok, _ in rule_checks(sig, bars)) else "reject"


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
    return {"action": d.action, "reasoning": d.reasoning[:200].strip(), "verdict": rule_verdict(sig, bars), "rule": rule_verdict(sig, bars),
            "model": MODEL, "ms": int((time.time() - t0) * 1000)}
