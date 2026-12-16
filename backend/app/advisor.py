"""Second opinion on auction signals from a small local model (Ollama).

Advisory only: it never places or blocks orders and never invents a trade. The strategy produces a signal;
the rules are measured in code and decide the verdict ("confirm" / "reject") and the written reason. The model answers BUY / SELL / HOLD
for the same facts as a second opinion; when its answer disagrees with the rules, the page shows a warning mark. Its own sentence is kept as
a note only. (A 3B model confirmed signals whose rules had FAILED and wrote reasons that contradicted them, so it does not decide or explain.)
"""
import os
import time
from functools import lru_cache
from typing import Literal

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")          # no banner, no daily update check to the internet
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
from pydantic import BaseModel  # noqa: E402
from pydantic_ai import Agent, NativeOutput  # noqa: E402
from pydantic_ai.models.openai import OpenAIChatModel  # noqa: E402
from pydantic_ai.providers.openai import OpenAIProvider  # noqa: E402

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")  # PydanticAI talks to Ollama's OpenAI-compatible /v1 endpoint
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
Reasoning: one short sentence, at most 15 words, with the key numbers. Refer to a rule as the word Rule and its number. If a rule failed, start with that rule. Use only numbers that appear below."""


def _hm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t + 19800))


def rule_checks(sig: dict, bars: list[dict]) -> list[tuple[str, str, bool, str]]:
    """The rules for the signal's setup, each measured on the last candles: (short name, rule, passed, the numbers)."""
    side, b = sig["side"], bars[-1]
    word = "BUY" if side > 0 else "SELL"
    delta_pct = b["delta"] / (b["volume"] or 1) * 100
    base = bars[-4] if len(bars) >= 4 else bars[0]
    cvd_move = b["cvd"] - base["cvd"]
    avg_vol = sum(x["volume"] for x in bars[-4:]) / len(bars[-4:])
    risk, reward = abs(sig["entry"] - sig["stop"]), abs(sig["target"] - sig["entry"])
    rr = ("reward is at least as far as the stop", reward >= risk, f"reward/risk {reward / risk:.1f}")
    if sig["setup"] == "breakout from value":
        imb = len(b["buy_imb"] if side > 0 else b["sell_imb"])
        prev = bars[-2] if len(bars) > 1 else None
        prev_pct = prev["delta"] / (prev["volume"] or 1) * 100 if prev else 0
        return [
            ("delta at least 25%", f"signal candle delta supports {word} and is at least 25% of its volume", delta_pct * side >= 25, f"delta {delta_pct:+.0f}% of volume"),
            ("CVD direction", f"CVD over the last 3 candles moves in the {word} direction", cvd_move * side > 0, f"CVD change {cvd_move:+,.0f}"),
            ("imbalanced row", f"at least 1 imbalanced row on the {word} side", imb >= 1, f"{imb} imbalanced rows"),
            ("previous candle", "previous candle shows no heavy delta against the trade", prev_pct * side > -25, f"previous candle delta {prev_pct:+.0f}%"),
        ]
    if sig["setup"].startswith("delta divergence"):
        dv, kind = sig["divergence"], "high" if side < 0 else "low"
        return [
            ("new extreme", f"price made a new {kind} beyond the earlier one", (dv["extreme"] - dv["prev_extreme"]) * -side > 0, f"{kind} {dv['extreme']:g} vs earlier {dv['prev_extreme']:g}"),
            ("CVD divergence", f"CVD did not follow: it is {'lower' if side < 0 else 'higher'} than at the earlier {kind}", (dv["cvd"] - dv["prev_cvd"]) * side > 0, f"CVD {dv['cvd']:,.0f} vs {dv['prev_cvd']:,.0f}"),
            ("delta supports", f"signal candle delta supports {word}", delta_pct * side > 0, f"delta {delta_pct:+.0f}% of volume"),
            ("reward vs stop", *rr),
        ]
    if sig["setup"].startswith("trapped"):
        tr, who = sig["trap"], "buyers" if side < 0 else "sellers"
        return [
            ("aggressive breakout", f"the trap candle closed beyond the range on aggressive {who}", tr["delta_pct"] >= 15 and tr["share_pct"] >= 25,
             f"trap candle delta {tr['delta_pct']}%, {tr['share_pct']}% of its volume traded beyond {tr['level']:g}"),
            ("back inside range", "price has closed back inside the range", (sig["entry"] - tr["level"]) * -side < 0, f"close {sig['entry']:g} vs range edge {tr['level']:g}"),
            ("delta supports", f"signal candle delta supports {word}", delta_pct * side > 0, f"delta {delta_pct:+.0f}% of volume"),
            ("reward vs stop", *rr),
        ]
    inside = sig["val"] <= sig["entry"] <= sig["vah"]
    return [  # absorption / exhaustion at a value edge: delta against the trade is expected
        ("back inside value", "candle closed back inside the value area", inside, f"close {sig['entry']:g}, value {sig['val']:g}-{sig['vah']:g}"),
        ("CVD not hard against", f"CVD is not falling hard against the {word} over the last 3 candles", cvd_move * side > -0.5 * avg_vol, f"CVD change {cvd_move:+,.0f}, average candle volume {avg_vol:,.0f}"),
        ("reward vs stop", *rr),
    ]


def build_prompt(underlying: str, sig: dict, bars: list[dict]) -> str:
    word = "BUY" if sig["side"] > 0 else "SELL"
    lines = [f"{i}. {'PASS' if ok else 'FAIL'}: {rule} ({detail})" for i, (_, rule, ok, detail) in enumerate(rule_checks(sig, bars), 1)]
    return (f"Market: {underlying}\nProposed: {word} ({sig['setup']}) at {sig['entry']:g}, stop {sig['stop']:g}, target {sig['target']:g}\n"
            "Rules:\n" + "\n".join(lines))


def rule_verdict(sig: dict, bars: list[dict]) -> str:
    return "confirm" if all(ok for _, _, ok, _ in rule_checks(sig, bars)) else "reject"


def explain(sig: dict, bars: list[dict]) -> str:
    """The reason for the verdict, written from the measured rules (the model's own sentence contradicted the rules too often)."""
    checks = rule_checks(sig, bars)
    failed = [f"Rule {i} ({short}): {detail}" for i, (short, _, ok, detail) in enumerate(checks, 1) if not ok]
    text = "Failed: " + "; ".join(failed) if failed else f"All {len(checks)} rules pass: " + "; ".join(c[3] for c in checks)
    return text[:250]


@lru_cache(maxsize=1)
def agent() -> Agent:
    """PydanticAI agent on the local Ollama model. NativeOutput = Ollama's JSON-schema mode (more dependable on small models than tool calls)."""
    model = OpenAIChatModel(MODEL, provider=OpenAIProvider(base_url=f"{OLLAMA_URL}/v1", api_key="ollama"))
    return Agent(model, output_type=NativeOutput(TradeDecision), instructions=SYSTEM, retries=1,
                 model_settings={"temperature": 0, "timeout": 180})


async def ask(underlying: str, sig: dict, bars: list[dict]) -> dict:
    """Raises on any failure (unreachable, model missing, malformed answer): the caller records no opinion."""
    t0 = time.time()
    d = (await agent().run(build_prompt(underlying, sig, bars))).output
    v = rule_verdict(sig, bars)
    return {"action": d.action, "reasoning": explain(sig, bars), "note": d.reasoning[:250].strip(), "verdict": v, "rule": v,
            "model": MODEL, "ms": int((time.time() - t0) * 1000)}
