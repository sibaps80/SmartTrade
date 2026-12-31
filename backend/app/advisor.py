"""Second opinion on auction signals from a small local model (Ollama).

Advisory only: it never places or blocks orders and never invents a trade. The strategy produces a signal;
the rules are measured in code and decide the verdict ("confirm" / "reject") and the written reason. The model answers BUY / SELL / HOLD
for the same facts; its answer is kept only as "model_action" and the page shows a warning mark when it did not follow the rules. "action" is
always the one the rules require. Its own sentence is kept as a note only. (A 3B model confirmed signals whose rules had FAILED and wrote reasons that contradicted them, so it does not decide or explain.)
"""
import json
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

from .orderflow.auction import CONT_DELTA, CONT_LOOKBACK, CONT_VOLUME  # noqa: E402

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")  # PydanticAI talks to Ollama's OpenAI-compatible /v1 endpoint
MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
ENABLED = os.environ.get("ADVISOR", "on").lower() != "off"


class TradeDecision(BaseModel):
    action: Literal["BUY", "SELL", "HOLD"]
    reasoning: str


SYSTEM = """You are a strict rule-compliance checker for an order-flow trading system.

The application has already calculated every rule. Treat those PASS/FAIL
results as authoritative. Do not recalculate, reinterpret, or override them.

MANDATORY DECISION:
1. If every rule is PASS, action must equal the proposed_side.
2. If even one rule is FAIL, action must be HOLD.
3. Never return BUY or SELL when failed_rule_ids is non-empty.
4. Never return HOLD when all rules pass.
5. Do not use market intuition, setup names, entry, stop, target, or reward/risk
   to override the rule results.

REASONING:
- If failed rules exist, identify their rule numbers.
- If no rules failed, say: "All rules pass."
- Maximum 12 words.
- Do not invent measurements or claim a failed rule passed.

Return only the required structured output."""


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
    if sig["setup"].startswith("continuation"):  # the same tests the strategy applied, re-measured on the candles
        n, prior = CONT_LOOKBACK, bars[:-1]
        last = prior[-n:]
        kind = "low" if side < 0 else "high"
        ext = min(x["l"] for x in last) if side < 0 else max(x["h"] for x in last)
        med = sorted(x["volume"] for x in prior)[len(prior) // 2] if prior else 0
        cvd_move = b["cvd"] - prior[-n]["cvd"] if len(prior) >= n else 0
        out_val = sig["entry"] < sig["val"] if side < 0 else sig["entry"] > sig["vah"]
        return [
            ("outside value", f"the candle closed {'below' if side < 0 else 'above'} the value area", out_val and bool(prior),
             f"close {sig['entry']:g}, value {sig['val']:g}-{sig['vah']:g}"),
            ("new extreme", f"the close is a new {kind} beyond the last {n} candles", len(prior) >= n and (sig["entry"] < ext if side < 0 else sig["entry"] > ext),
             f"close {sig['entry']:g} vs {kind} {ext:g}" if len(prior) >= n else f"only {len(prior)} earlier candles"),
            ("delta supports", f"signal candle delta supports {word} and is at least {CONT_DELTA * 100:.0f}% of its volume", delta_pct * side >= CONT_DELTA * 100,
             f"delta {delta_pct:+.0f}% of volume"),
            ("CVD trend", f"CVD over the last {n} candles moves in the {word} direction", cvd_move * side > 0, f"CVD change {cvd_move:+,.0f}"),
            ("volume", f"candle volume is at least {CONT_VOLUME:g} of the median candle", med > 0 and b["volume"] >= CONT_VOLUME * med,
             f"volume {b['volume']:,.0f} vs median {med:,.0f}"),
        ]
    inside = sig["val"] <= sig["entry"] <= sig["vah"]
    return [  # absorption / exhaustion at a value edge: delta against the trade is expected
        ("back inside value", "candle closed back inside the value area", inside, f"close {sig['entry']:g}, value {sig['val']:g}-{sig['vah']:g}"),
        ("CVD not hard against", f"CVD is not falling hard against the {word} over the last 3 candles", cvd_move * side > -0.5 * avg_vol, f"CVD change {cvd_move:+,.0f}, average candle volume {avg_vol:,.0f}"),
        ("reward vs stop", *rr),
    ]


def expected_action(sig: dict, checks: list[tuple[str, str, bool, str]]) -> str:
    """The only action the rules allow: the proposed side when every rule passes, otherwise HOLD."""
    return ("BUY" if sig["side"] > 0 else "SELL") if all(c[2] for c in checks) else "HOLD"


def build_prompt(underlying: str, sig: dict, bars: list[dict]) -> str:
    checks = rule_checks(sig, bars)
    failed = [i for i, c in enumerate(checks, 1) if not c[2]]
    decision = {
        "market": underlying,
        "setup": sig["setup"],
        "proposed_side": "BUY" if sig["side"] > 0 else "SELL",
        "rule_count": len(checks),
        "passed_rule_count": len(checks) - len(failed),
        "failed_rule_ids": failed,
        "rules": [{"id": i, "rule": short, "status": "PASS" if ok else "FAIL", "measurement": detail} for i, (short, _, ok, detail) in enumerate(checks, 1)],
        "expected_action": expected_action(sig, checks),   # last on purpose: placed before the rules, llama3.2:3b answered HOLD to valid SELLs
    }
    return ("Check the following pre-calculated trading rules.\n"
            "Apply the mandatory decision policy from your system instructions.\n"
            "Do not change any rule status.\n\n" + json.dumps(decision, separators=(",", ":")))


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
    """The rules decide "action" and "verdict"; the model's answer is kept for comparison only.
    Raises on any failure (unreachable, model missing, malformed answer): the caller records no opinion."""
    t0 = time.time()
    expected = expected_action(sig, rule_checks(sig, bars))
    d = (await agent().run(build_prompt(underlying, sig, bars))).output
    v = rule_verdict(sig, bars)
    return {"action": expected, "verdict": v, "rule": v, "reasoning": explain(sig, bars),
            "model_action": d.action, "model_consistent": d.action == expected, "model_disagrees": d.action != expected,
            "note": d.reasoning[:250].strip(), "model": MODEL, "ms": int((time.time() - t0) * 1000)}
