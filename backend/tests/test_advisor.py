import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from app import advisor

SIG = {"t": 1_700_000_000, "side": -1, "setup": "breakout from value", "entry": 25797.6, "stop": 25838.6, "target": 25715.6,
       "val": 25800.0, "poc": 25855.0, "vah": 25910.0, "depth": 0.27}
BARS = [{"t": 1_700_000_000 - 300 * i, "o": 25800, "h": 25820, "l": 25790, "c": 25810, "volume": 10000, "delta": -2000,
         "cvd": -50000 - i, "buy_imb": [], "sell_imb": [25800.0]} for i in range(6)]


def model(content, seen=None):
    """A stand-in for the Ollama model: answers with the given text and records what it was sent."""
    def fn(messages, info):
        if seen is not None:
            seen.append(messages)
        return ModelResponse(parts=[TextPart(content)])
    return FunctionModel(fn)


def rules(prompt):
    """The decision record in the prompt, and its rules as "1. PASS: name (measurement)" lines."""
    d = json.loads(prompt[prompt.index("{"):])
    return d, "\n".join(f"{r['id']}. {r['status']}: {r['rule']} ({r['measurement']})" for r in d["rules"])


def ask(content, bars, sig=SIG, seen=None):
    async def go():
        with advisor.agent().override(model=model(content, seen)):
            return await advisor.ask("NIFTY", sig, bars)
    return asyncio.run(go())


def strong_bars():
    bars = [dict(b) for b in sorted(BARS, key=lambda x: x["t"])]
    for i, b in enumerate(bars):
        b.update(delta=-4000, cvd=-50000 - 4000 * i)
    return bars


def test_rules_are_measured_in_code_and_marked_pass_or_fail():
    d, p = rules(advisor.build_prompt("NIFTY", SIG, strong_bars()))
    assert p.count("PASS:") == 4 and "FAIL" not in p and "delta -40% of volume" in p and "1 imbalanced rows" in p
    assert d["failed_rule_ids"] == [] and d["passed_rule_count"] == d["rule_count"] == 4 and d["expected_action"] == d["proposed_side"] == "SELL"
    _, weak = rules(advisor.build_prompt("NIFTY", SIG, BARS))          # every candle only -20%: below the 25% rule
    assert "FAIL: delta at least 25%" in weak
    assert advisor.rule_verdict(SIG, strong_bars()) == "confirm" and advisor.rule_verdict(SIG, BARS) == "reject"


def test_buy_into_selling_fails_the_rules():
    buy = dict(SIG, side=1, stop=25756.6, target=25879.6)
    _, p = rules(advisor.build_prompt("NIFTY", buy, strong_bars()))
    assert p.count("FAIL:") >= 3 and advisor.rule_verdict(buy, strong_bars()) == "reject"


def test_responsive_setup_expects_delta_against_the_trade():
    resp = dict(SIG, setup="absorption at value edge", side=1, entry=25805.0, stop=25780.0, target=25855.0)
    bars = strong_bars()
    for b in bars:
        b.update(cvd=-50000)        # CVD flat: not falling hard
    _, p = rules(advisor.build_prompt("NIFTY", resp, bars))
    assert p.count("PASS:") == 3
    assert advisor.rule_verdict(resp, bars) == "confirm"


BUY = dict(SIG, side=1, stop=25756.6, target=25879.6)


def buy_bars(fails):
    """BUY breakout candles on which exactly `fails` of the 4 rules fail."""
    bars = [dict(b, buy_imb=[25800.0]) for b in sorted(BARS, key=lambda x: x["t"])]
    for i, b in enumerate(bars):
        b.update(delta=4000, cvd=4000 * i)
    if fails >= 1:
        bars[-1]["buy_imb"] = []
    if fails >= 2:
        bars[-1]["delta"] = 1100        # +11%
    if fails >= 3:
        bars[-1]["cvd"] = bars[-4]["cvd"] - 6
    return bars


def sell_bars(fails):
    bars = strong_bars()
    if fails >= 1:
        bars[-1]["sell_imb"] = []
    if fails >= 2:
        bars[-1]["delta"] = -1100
    return bars


@pytest.mark.parametrize("answer", ["BUY", "SELL", "HOLD"])
@pytest.mark.parametrize("sig,bars,fails,expected", [
    (BUY, buy_bars(0), 0, "BUY"), (SIG, sell_bars(0), 0, "SELL"), (BUY, buy_bars(1), 1, "HOLD"),
    (SIG, sell_bars(1), 1, "HOLD"), (BUY, buy_bars(3), 3, "HOLD"), (SIG, sell_bars(2), 2, "HOLD")])
def test_the_action_always_follows_the_rules_whatever_the_model_answers(sig, bars, fails, expected, answer):
    d, _ = rules(advisor.build_prompt("NIFTY", sig, bars))
    assert len(d["failed_rule_ids"]) == fails and d["expected_action"] == expected
    r = ask(json.dumps({"action": answer, "reasoning": "x"}), bars, sig)
    assert r["action"] == expected and r["verdict"] == r["rule"] == ("reject" if fails else "confirm")
    assert r["model_action"] == answer and r["model_consistent"] == (answer == expected) and r["model_disagrees"] == (answer != expected)


def test_the_model_gets_the_instructions_and_the_measured_rules():
    seen = []
    ask('{"action":"HOLD","reasoning":"Rule 1 FAIL"}', BARS, seen=seen)
    request = seen[0][-1]
    assert "MANDATORY DECISION" in request.instructions
    d, p = rules(request.parts[0].content)
    assert d["failed_rule_ids"] == [1] and "1. FAIL: delta at least 25%" in p


def test_the_reason_is_written_from_the_rules_not_by_the_model():
    r = ask('{"action":"SELL","reasoning":"Rule 1 failed: nonsense"}', BARS)      # model's own words are kept only as a note
    assert r["note"] == "Rule 1 failed: nonsense"
    assert r["reasoning"] == "Failed: Rule 1 (delta at least 25%): delta -20% of volume"
    ok = ask('{"action":"HOLD","reasoning":"x"}', strong_bars())
    assert ok["reasoning"].startswith("All 4 rules pass: delta -40% of volume; CVD change") and "failed" not in ok["reasoning"].lower()


@pytest.mark.parametrize("content", ["not json", '{"action":"MAYBE","reasoning":"x"}', '{"action":"BUY"}'])
def test_bad_answers_raise_so_no_opinion_is_recorded(content):
    with pytest.raises(Exception):
        ask(content, BARS)


def test_rules_are_numbered_in_the_prompt():
    _, p = rules(advisor.build_prompt("NIFTY", SIG, BARS))
    assert "1. FAIL: delta at least 25%" in p and "\n4. PASS: previous candle" in p


def test_divergence_signal_has_its_own_rules():
    sig = {"t": 1, "side": -1, "setup": "delta divergence at high", "entry": 106, "stop": 109, "target": 102.5, "val": 101, "poc": 102.5,
           "vah": 105, "depth": None, "divergence": {"extreme": 108, "cvd": 600, "prev_extreme": 106.5, "prev_cvd": 1000}}
    bars = [{"t": 0, "o": 107, "h": 107, "l": 105.5, "c": 106, "volume": 195, "delta": -85, "cvd": 515, "buy_imb": [], "sell_imb": []}]
    _, p = rules(advisor.build_prompt("NIFTY", sig, bars))
    assert "1. PASS: new extreme" in p and "2. PASS: CVD divergence" in p and "CVD 600 vs 1,000" in p
    assert advisor.rule_verdict(sig, bars) == "confirm"
    assert advisor.rule_verdict(dict(sig, divergence=dict(sig["divergence"], cvd=1200)), bars) == "reject"


def test_trapped_traders_signal_has_its_own_rules():
    sig = {"t": 1, "side": -1, "setup": "trapped buyers above the range", "entry": 105.8, "stop": 109, "target": 101.5, "val": 100, "poc": 101.5,
           "vah": 103, "depth": None, "trap": {"level": 106, "extreme": 108, "delta_pct": 79, "share_pct": 75}}
    bars = [{"t": 0, "o": 107, "h": 107, "l": 105, "c": 105.8, "volume": 460, "delta": -320, "cvd": 0, "buy_imb": [], "sell_imb": []}]
    _, p = rules(advisor.build_prompt("NIFTY", sig, bars))
    assert "1. PASS: aggressive breakout" in p and "79%, 75% of its volume traded beyond 106" in p
    assert advisor.rule_verdict(sig, bars) == "confirm"
    assert advisor.rule_verdict(dict(sig, entry=106.5), bars) == "reject"        # not back inside the range


def cont_bars(side):
    """Seven earlier quiet candles, then a signal candle that closes beyond value at a new extreme with aggressive delta."""
    bars = [{"t": 1_700_000_000 + 300 * i, "o": 100, "h": 102, "l": 98, "c": 100, "volume": 1000, "delta": 0, "cvd": 0, "buy_imb": [], "sell_imb": []}
            for i in range(7)]
    bars.append({"t": 1_700_000_000 + 300 * 7, "o": 100, "h": 101, "l": 90, "c": 91, "volume": 2000, "delta": -800, "cvd": -800, "buy_imb": [], "sell_imb": []})
    if side > 0:
        for b in bars[-1:]:
            b.update(o=100, h=110, l=99, c=109, delta=800, cvd=800)
    return bars


def test_continuation_has_its_own_rules():
    sell = {"t": 0, "side": -1, "setup": "continuation: new low outside value", "entry": 91.0, "stop": 103.0, "target": 67.0, "val": 97.0, "poc": 100.0, "vah": 103.0, "depth": None}
    _, p = rules(advisor.build_prompt("NIFTY", sell, cont_bars(-1)))
    assert p.count("PASS:") == 5 and "FAIL" not in p and advisor.rule_verdict(sell, cont_bars(-1)) == "confirm"
    buy = dict(sell, side=1, setup="continuation: new high outside value", entry=109.0, stop=96.0, target=135.0, val=97.0, vah=103.0)
    assert advisor.rule_verdict(buy, cont_bars(1)) == "confirm"
    assert advisor.rule_verdict(buy, cont_bars(-1)) == "reject"          # a BUY on a falling candle fails
    weak = cont_bars(-1)
    weak[-1].update(delta=-50, cvd=100, volume=500, c=99.0)
    sell_weak = dict(sell, entry=99.0)
    _, p = rules(advisor.build_prompt("NIFTY", sell_weak, weak))
    assert p.count("FAIL:") == 5 and advisor.rule_verdict(sell_weak, weak) == "reject"
    assert advisor.rule_verdict(sell, cont_bars(-1)[-3:]) == "reject"    # too few candles to judge a 6-candle extreme
