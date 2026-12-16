import asyncio
import json

import httpx
import pytest

from app import advisor

SIG = {"t": 1_700_000_000, "side": -1, "setup": "breakout from value", "entry": 25797.6, "stop": 25838.6, "target": 25715.6,
       "val": 25800.0, "poc": 25855.0, "vah": 25910.0, "depth": 0.27}
BARS = [{"t": 1_700_000_000 - 300 * i, "o": 25800, "h": 25820, "l": 25790, "c": 25810, "volume": 10000, "delta": -2000,
         "cvd": -50000 - i, "buy_imb": [], "sell_imb": [25800.0]} for i in range(6)]


def client(reply, seen=None):
    def handler(req):
        if seen is not None:
            seen.append(json.loads(req.content))
        return reply(req)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok(content):
    return lambda req: httpx.Response(200, json={"message": {"content": content}})


def run(coro):
    return asyncio.run(coro)


def strong_bars():
    bars = [dict(b) for b in sorted(BARS, key=lambda x: x["t"])]
    for i, b in enumerate(bars):
        b.update(delta=-4000, cvd=-50000 - 4000 * i)
    return bars


def test_rules_are_measured_in_code_and_marked_pass_or_fail():
    p = advisor.build_prompt("NIFTY", SIG, strong_bars())
    assert p.count("PASS:") == 4 and "FAIL" not in p and "delta -40% of volume" in p and "1 imbalanced rows" in p
    weak = advisor.build_prompt("NIFTY", SIG, BARS)          # every candle only -20%: below the 25% rule
    assert "FAIL: signal candle delta supports SELL" in weak
    assert advisor.rule_verdict(SIG, strong_bars()) == "confirm" and advisor.rule_verdict(SIG, BARS) == "reject"


def test_buy_into_selling_fails_the_rules():
    buy = dict(SIG, side=1, stop=25756.6, target=25879.6)
    p = advisor.build_prompt("NIFTY", buy, strong_bars())
    assert p.count("FAIL:") >= 3 and advisor.rule_verdict(buy, strong_bars()) == "reject"


def test_responsive_setup_expects_delta_against_the_trade():
    resp = dict(SIG, setup="absorption at value edge", side=1, entry=25805.0, stop=25780.0, target=25855.0)
    bars = strong_bars()
    for b in bars:
        b.update(cvd=-50000)        # CVD flat: not falling hard
    p = advisor.build_prompt("NIFTY", resp, bars)
    assert p.count("PASS:") == 3
    assert advisor.rule_verdict(resp, bars) == "confirm"


def test_verdict_comes_from_the_rules_not_from_the_model():
    async def go(action, bars):
        body = json.dumps({"action": action, "reasoning": "x"})
        async with client(ok(body)) as c:
            return await advisor.ask(c, "NIFTY", SIG, bars)
    r = run(go("SELL", BARS))            # model says SELL but the rules FAIL: still rejected
    assert r["verdict"] == "reject" and r["action"] == "SELL"
    r = run(go("HOLD", strong_bars()))   # model says HOLD but every rule passes: still confirmed
    assert r["verdict"] == "confirm" and r["action"] == "HOLD"


def test_request_is_schema_constrained_and_deterministic():
    seen = []
    async def go():
        async with client(ok('{"action":"HOLD","reasoning":"x"}'), seen) as c:
            await advisor.ask(c, "NIFTY", SIG, BARS)
    run(go())
    body = seen[0]
    assert body["format"]["properties"]["action"] and body["options"]["temperature"] == 0 and body["stream"] is False


@pytest.mark.parametrize("reply", [
    ok("not json"),
    ok('{"action":"MAYBE","confidence":50,"reasoning":"x"}'),
    ok('{"action":"BUY"}'),
    lambda req: httpx.Response(404, json={"error": "model not found"}),
])
def test_bad_answers_raise_so_no_opinion_is_recorded(reply):
    async def go():
        async with client(reply) as c:
            await advisor.ask(c, "NIFTY", SIG, BARS)
    with pytest.raises(Exception):
        run(go())
