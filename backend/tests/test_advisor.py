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


def test_prompt_has_the_numbers_the_rules_need():
    p = advisor.build_prompt("NIFTY", SIG, BARS)
    assert "SELL (breakout from value)" in p and "VAL 25800" in p and "-20%" in p and "reward/risk 2.0" in p
    assert p.count("\n") >= 7 and len([l for l in p.splitlines() if l[:2].isdigit()]) == 5  # five candle rows


def test_same_side_confirms_hold_and_opposite_reject():
    async def go(action):
        body = json.dumps({"action": action, "confidence": 70, "reasoning": "Negative delta, falling CVD"})
        async with client(ok(body)) as c:
            return await advisor.ask(c, "NIFTY", SIG, BARS)
    assert run(go("SELL"))["verdict"] == "confirm"
    assert run(go("HOLD"))["verdict"] == "reject"
    assert run(go("BUY"))["verdict"] == "reject"


def test_request_is_schema_constrained_and_deterministic():
    seen = []
    async def go():
        async with client(ok('{"action":"HOLD","confidence":10,"reasoning":"x"}'), seen) as c:
            await advisor.ask(c, "NIFTY", SIG, BARS)
    run(go())
    body = seen[0]
    assert body["format"]["properties"]["action"] and body["options"]["temperature"] == 0 and body["stream"] is False


@pytest.mark.parametrize("reply", [
    ok("not json"),
    ok('{"action":"MAYBE","confidence":50,"reasoning":"x"}'),
    ok('{"action":"BUY","confidence":500,"reasoning":"x"}'),
    lambda req: httpx.Response(404, json={"error": "model not found"}),
])
def test_bad_answers_raise_so_no_opinion_is_recorded(reply):
    async def go():
        async with client(reply) as c:
            await advisor.ask(c, "NIFTY", SIG, BARS)
    with pytest.raises(Exception):
        run(go())
