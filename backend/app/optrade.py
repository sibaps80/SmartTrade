"""Option trades on index signals.

When an alert signal appears in a market that is switched on (paper or live), buy the at-the-money option on the signal's side
(BUY signal -> call, SELL signal -> put) with a limit order a few rupees under the option's last price. The trade follows the index signal:
when the signal ends (target, stop, trail, time exit) the option is sold, or the unfilled limit order is cancelled.
Once the option is in profit by `lock_profit` rupees, the stop moves to the buy price ("cost").

All market access goes through an `io` object (DhanIO below, a fake in the tests). Paper trades only read prices:
a limit order is "filled" when the option's last price touches it.
"""
import math
import time
from datetime import datetime, timedelta, timezone

from . import instruments
from .brokers import dhan

MARKETS = ("NIFTY", "BANKNIFTY", "SENSEX", "CRUDEOIL")
DEFAULT_OPTIONS = {"offset": 5.0, "lock_profit": 1000.0, "max_lots": 10, "markets": {u: {"mode": "off", "lots": 1} for u in MARKETS}}
FRESH = 600                       # a signal is only entered within 10 minutes of its candle closing (after a restart, old open signals are left alone)
ACTIVE = ("pending", "filled", "exiting")
INDEX_ID = {"NIFTY": "13", "BANKNIFTY": "25", "SENSEX": "51"}   # Dhan index security ids (segment IDX_I)


def ist_day(ts: float) -> str:
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")


def validate(body: dict, current: dict) -> dict:
    """The new options settings from a request, or ValueError. Unknown keys are ignored."""
    out = {"offset": current["offset"], "lock_profit": current["lock_profit"], "max_lots": current["max_lots"],
           "markets": {u: dict(m) for u, m in current["markets"].items()}}
    for k, lo in (("offset", 0), ("lock_profit", 0)):
        if k in body:
            if not isinstance(body[k], (int, float)) or isinstance(body[k], bool) or body[k] < lo or (k == "lock_profit" and body[k] <= 0):
                raise ValueError(f"{k} must be a positive number" if k == "lock_profit" else f"{k} must be 0 or more")
            out[k] = float(body[k])
    for u, m in (body.get("markets") or {}).items():
        if u not in out["markets"]:
            raise ValueError(f"unknown market {u}")
        if "mode" in m:
            if m["mode"] not in ("off", "paper", "live"):
                raise ValueError("mode must be off, paper or live")
            out["markets"][u]["mode"] = m["mode"]
        if "lots" in m:
            if not isinstance(m["lots"], int) or isinstance(m["lots"], bool) or not 1 <= m["lots"] <= out["max_lots"]:
                raise ValueError(f"lots must be a whole number from 1 to {out['max_lots']}")
            out["markets"][u]["lots"] = m["lots"]
    return out


def newly_live(old: dict, new: dict) -> list[str]:
    return [u for u, m in new["markets"].items() if m["mode"] == "live" and old["markets"].get(u, {}).get("mode") != "live"]


def down(price: float, tick: float) -> float:
    """price rounded down to a whole number of ticks"""
    return round(math.floor(price / tick + 1e-9) * tick, 4)


class DhanIO:
    """Prices, contracts and orders from Dhan."""
    live = True

    def __init__(self, client_id: str, token: str):
        self.cid, self.token = client_id, token

    async def spot(self, u: str, fut_id: str | None) -> float | None:
        pair = ("IDX_I", INDEX_ID[u]) if u in INDEX_ID else ("MCX_COMM", str(fut_id))   # crude options are on the crude future
        return (await self.ltps({pair})).get(pair)

    async def contract(self, u: str, side: int, spot: float) -> dict:
        return await instruments.atm_option(u, spot, side, ist_day(time.time()))

    async def ltps(self, pairs) -> dict:
        return await dhan.ltp(self.cid, self.token, pairs)

    async def place(self, seg, sid, side, qty, otype, price=0.0, trigger=0.0, tag="") -> str:
        return await dhan.place(self.cid, self.token, seg, sid, side, qty, otype, price, trigger, tag)

    async def status(self, oid: str) -> dict:
        return await dhan.order_status(self.cid, self.token, oid)

    async def cancel(self, oid: str):
        await dhan.cancel(self.cid, self.token, oid)


class OptionTrader:
    def __init__(self, save):
        self.save = save            # async (trade dict) -> None
        self.trades: dict[tuple, dict] = {}
        self.errors: dict[str, str] = {}

    def load(self, rows: list[dict]):
        for tr in rows:
            self.trades[(tr["u"], tr["t"])] = tr

    def unmanaged(self) -> list[dict]:
        return [t for t in self.trades.values() if t["mode"] == "live" and t["state"] in ACTIVE]

    async def step(self, cfg: dict, signals: dict, io, now: float, tf: int = 300):
        if io is None:
            return
        for u, m in cfg["markets"].items():
            if m["mode"] == "off" or u not in signals:
                continue
            for x in signals[u]["signals"]:
                if (u, x["t"]) in self.trades or x["result"] != "open" or now > x["t"] + tf + FRESH or x.get("blocked"):
                    continue
                try:
                    await self._enter(u, x, m, cfg, signals[u], io, now)
                except Exception as e:  # noqa: BLE001  nothing was ordered yet: try again on the next pass (until the signal is no longer fresh)
                    msg = f"{type(e).__name__}: {e}"[:160]
                    if self.errors.get(u) != msg:
                        print(f"option entry {u}: {msg}", flush=True)
                    self.errors[u] = msg
        active = [t for t in self.trades.values() if t["state"] in ACTIVE]
        if not active:
            return
        try:
            quotes = await io.ltps({(t["seg"], t["sid"]) for t in active})
        except Exception as e:  # noqa: BLE001
            print(f"option quotes: {type(e).__name__}: {e}"[:160], flush=True)
            quotes = {}
        for t in active:
            try:
                await self._manage(t, quotes.get((t["seg"], t["sid"])), signals, cfg, io, now)
            except Exception as e:  # noqa: BLE001
                t["note"] = f"{type(e).__name__}: {e}"[:160]
                print(f"option trade {t['u']} {t['symbol']}: {t['note']}", flush=True)

    # ---- entry -----------------------------------------------------------------
    async def _enter(self, u, x, m, cfg, sig_u, io, now):
        spot = await io.spot(u, sig_u.get("security_id"))
        if not spot:
            raise RuntimeError("no index price")
        c = await io.contract(u, x["side"], spot)
        ltp = (await io.ltps({(c["segment"], c["sid"])})).get((c["segment"], c["sid"]))
        if not ltp:
            raise RuntimeError(f"no price for {c['symbol']}")
        lots = min(m["lots"], cfg["max_lots"])
        limit = down(ltp - cfg["offset"], c["tick"])
        tr = {"u": u, "t": x["t"], "side": x["side"], "setup": x["setup"], "mode": m["mode"], "state": "pending", "created": now,
              "symbol": c["symbol"], "seg": c["segment"], "sid": c["sid"], "strike": c["strike"], "opt": c["opt_type"], "expiry": c["expiry"],
              "tick": c["tick"], "lots": lots, "qty": lots * c["lot_size"], "mult": c["multiplier"], "spot": spot, "ltp0": ltp, "limit": limit,
              "locked": False, "sl": None, "order_id": None, "sl_order_id": None, "exit_order_id": None, "fill": None, "exit": None,
              "pnl": None, "last": ltp, "note": "", "log": [[now, f"signal {u} {'BUY' if x['side'] > 0 else 'SELL'} {x['setup']}: {c['symbol']} last {ltp}, limit {limit}"]]}
        if limit < c["tick"]:
            tr.update(state="skipped", note=f"premium {ltp} is too low for a limit {cfg['offset']} under it")
        elif m["mode"] == "live":
            try:
                tr["order_id"] = await io.place(c["segment"], c["sid"], "BUY", tr["qty"], "LIMIT", price=limit, tag=f"opt{int(x['t'])}")
            except Exception as e:  # noqa: BLE001  the order may or may not exist: never retry a buy on its own
                tr.update(state="rejected", note=f"buy order failed ({type(e).__name__}: {e}): check the Dhan order book"[:200])
        self.trades[(u, x["t"])] = tr
        self.errors.pop(u, None)
        await self.save(tr)

    # ---- management ------------------------------------------------------------
    @staticmethod
    def _log(tr, now, msg):
        tr["log"].append([now, msg])

    def _filled(self, tr, price, qty, now):
        tr.update(state="filled", fill=price, qty=qty or tr["qty"], filled_at=now)
        self._log(tr, now, f"bought {tr['qty']} @ {price}")

    def _done(self, tr, price, reason, now):
        tr.update(state="exited", exit=price, exit_reason=reason, exited_at=now, pnl=round((price - tr["fill"]) * tr["qty"] * tr["mult"], 2))
        self._log(tr, now, f"sold @ {price} ({reason}), P&L {tr['pnl']}")

    async def _manage(self, tr, ltp, signals, cfg, io, now):
        if ltp:
            tr["last"] = ltp
        live, u = tr["mode"] == "live", tr["u"]
        sig = None
        if u in signals:  # no scan of this market yet (e.g. just after a restart): leave the trade alone
            sig = next((x for x in signals[u]["signals"] if x["t"] == tr["t"]), None)
        ended = u in signals and (sig is None or sig["result"] != "open")
        reason = f"index {sig['result']}" if sig else "signal gone"
        before = (tr["state"], tr["locked"])

        if tr["state"] == "pending":
            if live:
                s = await io.status(tr["order_id"])
                if s["status"] == "TRADED":
                    self._filled(tr, s["avg"], s["qty"], now)
                elif s["status"] in ("REJECTED", "CANCELLED", "EXPIRED"):
                    tr.update(state="cancelled", note=f"order {s['status'].lower()}")
            elif ltp is not None and ltp <= tr["limit"]:
                self._filled(tr, tr["limit"], tr["qty"], now)   # a limit order fills at its price once the market touches it
            if tr["state"] == "pending" and ended:   # the index trade is over and the order never filled
                if live:
                    try:
                        await io.cancel(tr["order_id"])
                    except Exception as e:  # noqa: BLE001  it may have filled a moment ago: look again
                        tr["note"] = f"cancel: {e}"[:160]
                    s = await io.status(tr["order_id"])
                    if s["status"] in ("TRADED", "PART_TRADED") and s["qty"]:
                        self._filled(tr, s["avg"], s["qty"], now)
                if tr["state"] == "pending":
                    tr["state"] = "cancelled"
                    self._log(tr, now, f"order cancelled, never filled ({reason})")
                    tr["note"] = tr["note"] or f"never filled; {reason}"

        if tr["state"] == "filled":
            if tr["locked"] and live and tr["sl_order_id"]:  # the stop at cost rests at the exchange: has it been hit?
                s = await io.status(tr["sl_order_id"])
                if s["status"] == "TRADED":
                    tr["exit_order_id"] = tr["sl_order_id"]
                    self._done(tr, s["avg"], "stop at cost", now)
            if tr["state"] == "filled":
                if ended:
                    await self._exit(tr, reason, io, now)
                elif tr["locked"] and (not live or not tr["sl_order_id"]) and ltp is not None and ltp <= tr["fill"]:
                    await self._exit(tr, "stop at cost", io, now)   # paper, or the exchange stop could not be placed: watch the price ourselves
                elif not tr["locked"] and ltp is not None and (ltp - tr["fill"]) * tr["qty"] * tr["mult"] >= cfg["lock_profit"]:
                    tr.update(locked=True, sl=tr["fill"])
                    self._log(tr, now, f"profit reached {cfg['lock_profit']:g}: stop moved to cost {tr['fill']}")
                    if live:
                        try:
                            tr["sl_order_id"] = await io.place(tr["seg"], tr["sid"], "SELL", tr["qty"], "STOP_LOSS_MARKET", trigger=tr["fill"], tag=f"sl{int(tr['t'])}")
                        except Exception as e:  # noqa: BLE001
                            tr["note"] = f"stop at cost not placed ({e}): watching the price instead"[:200]

        elif tr["state"] == "exiting":
            s = await io.status(tr["exit_order_id"])
            if s["status"] == "TRADED":
                self._done(tr, s["avg"], tr["exit_reason"], now)
            elif s["status"] in ("REJECTED", "CANCELLED", "EXPIRED"):
                tr.update(state="exit_failed", note=f"sell order {s['status'].lower()}: sell it by hand")

        if (tr["state"], tr["locked"]) != before or tr["state"] in ACTIVE:
            await self.save(tr)

    async def _exit(self, tr, reason, io, now):
        if tr["mode"] != "live":
            self._done(tr, tr["last"], reason, now)
            return
        if tr["sl_order_id"]:   # take the resting stop away first; it may have been hit meanwhile
            try:
                await io.cancel(tr["sl_order_id"])
            except Exception as e:  # noqa: BLE001
                tr["note"] = f"cancel stop: {e}"[:160]
            s = await io.status(tr["sl_order_id"])
            if s["status"] == "TRADED":
                tr["exit_order_id"] = tr["sl_order_id"]
                self._done(tr, s["avg"], "stop at cost", now)
                return
        tr["exit_reason"] = reason
        try:
            tr["exit_order_id"] = await io.place(tr["seg"], tr["sid"], "SELL", tr["qty"], "MARKET", tag=f"ex{int(tr['t'])}")
            tr["state"] = "exiting"
            self._log(tr, now, f"sell order placed ({reason})")
        except Exception as e:  # noqa: BLE001  not retried on its own: the order may exist
            tr.update(state="exit_failed", note=f"sell order failed ({type(e).__name__}: {e}): sell it by hand"[:200])
