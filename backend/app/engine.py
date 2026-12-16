"""Live orderflow engine: ticks -> footprint bars -> signals -> risk -> broker."""
from __future__ import annotations
import asyncio
import time
import pandas as pd
from . import indicators as ind
from .config import Settings
from .orderflow.footprint import FootprintBuilder
from .orderflow.signals import OFConfig, evaluate


def ist_hhmm(ts: float) -> str:
    t = time.gmtime(ts + 19800)
    return f"{t.tm_hour:02d}:{t.tm_min:02d}"


class Engine:
    def __init__(self, settings: Settings, broker, broadcast, simulated: bool = False):
        self.s, self.broker, self.broadcast, self.simulated = settings, broker, broadcast, simulated
        self.fb = FootprintBuilder(settings.timeframe_sec, settings.row_size or settings.tick)
        self.cfg = OFConfig(**settings.of)
        self.bars: list[dict] = []     # closed bars (to_dict)
        self.ohlc: list[dict] = []
        self.bid = self.ask = None
        self.depth_ratio = None
        self.pos: dict | None = None
        self.realized = 0.0
        self.trades_today = 0
        self.cooldown = 0
        self.halted = ""
        self.running = False
        self.last_price = None
        self.log: list[dict] = []
        self.feed: dict = {}
        self.ticks = 0
        self.qty = settings.lots * settings.lot_size
        self.mult = settings.multiplier or 1
        mcx = settings.inst.get("dhan_segment") == "MCX_COMM"  # commodities trade into the night
        self.entry_from = "09:00" if mcx else settings.entry_from
        self.entry_until = "23:00" if mcx else settings.entry_until
        self.squareoff_at = "23:15" if mcx else settings.squareoff_at

    # ---- feed handler -------------------------------------------------
    async def on_event(self, ev: dict):
        if not self.running:
            return
        if ev["type"] == "feed":
            prev = self.feed.get(ev["name"], {})
            self.feed[ev["name"]] = {"state": ev["state"], "detail": ev["detail"] or (prev.get("detail", "") if ev["state"] == "connecting" else "")}
            if ev["state"] == "error" and prev.get("detail") != ev["detail"]:
                prev_detail = ev["detail"]
                await self._event("error", {"error": f'{ev["name"]} feed: {prev_detail}'})
            await self.broadcast({"type": "feed", "feed": self.feed, "ticks": self.ticks})
            return
        if ev["type"] == "depth":
            self._depth(ev)
            return
        ts, px, q = ev["ts"], ev["price"], ev["qty"]
        self.last_price = px
        self.ticks += 1
        closed = self.fb.on_trade(ts, px, q, self.bid, self.ask)
        await self._manage_position(ts, px)
        if closed:
            await self._on_bar(closed, ts)
        await self.broadcast({"type": "tick", "price": px, "bar": self.fb.bar.to_dict(self.cfg.imb_ratio, self.cfg.min_level_vol) if self.fb.bar else None,
                              "pos": self.pos, "pnl": self.pnl(px), "depth_ratio": self.depth_ratio, "halted": self.halted})

    def _depth(self, ev):
        b, a = ev["bids"], ev["asks"]
        if b and a:
            self.bid, self.ask = b[0][0], a[0][0]
            bq, aq = sum(q for _, q in b), sum(q for _, q in a)
            self.depth_ratio = round(bq / aq, 3) if aq else None

    def pnl(self, px=None):
        unreal = 0.0
        if self.pos and px:
            unreal = (px - self.pos["entry"]) * self.pos["side"] * self.pos["qty"] * self.mult
        return {"realized": round(self.realized, 2), "unrealized": round(unreal, 2), "trades": self.trades_today}

    # ---- bar close ----------------------------------------------------
    async def _on_bar(self, bar, ts):
        d = bar.to_dict(self.cfg.imb_ratio, self.cfg.min_level_vol)
        d["partial"] = not self.bars   # first bar after start is incomplete
        self.bars.append(d)
        self.ohlc.append({"t": pd.Timestamp(bar.start + 19800, unit="s"), "open": bar.open, "high": bar.high,
                          "low": bar.low, "close": bar.close, "volume": bar.volume})
        self.bars, self.ohlc = self.bars[-300:], self.ohlc[-300:]
        df = pd.DataFrame(self.ohlc).set_index("t")
        ctx = {"depth_ratio": self.depth_ratio, "vwap": float(ind.vwap(df).iloc[-1]),
               "adx": float(ind.adx(df)["adx"].iloc[-1]), "atr": float(ind.atr(df).iloc[-1])}
        self.ctx = ctx
        # NaN (indicator warm-up) is not valid JSON: the browser would drop the whole bar message
        await self.broadcast({"type": "bar", "bar": d, "ctx": {k: (None if v != v else v) for k, v in ctx.items()}})
        if self.cooldown > 0:
            self.cooldown -= 1
        sig = evaluate(bar, self.cfg, ctx)
        if sig:
            await self._event("signal", sig.to_dict())
            await self._try_enter(sig, ctx, ts)

    # ---- risk + execution --------------------------------------------
    def _in_window(self, ts):
        if self.simulated:
            return True
        h = ist_hhmm(ts)
        return self.entry_from <= h < self.entry_until

    async def _try_enter(self, sig, ctx, ts):
        s = self.s
        if self.pos or self.halted or self.cooldown > 0:
            return
        if not self._in_window(ts):
            return await self._event("skip", {"reason": "outside entry window"})
        if self.trades_today >= s.max_trades_per_day:
            return await self._event("skip", {"reason": "max trades/day"})
        atr = ctx.get("atr")
        dist = atr * s.sl_atr if atr == atr and atr else s.fallback_stop_pts
        tp_dist = atr * s.tp_atr if atr == atr and atr else s.fallback_stop_pts * 2
        side = "BUY" if sig.side > 0 else "SELL"
        try:
            fill = await self.broker.place_order(s.inst, side, self.qty, self.last_price, tag=f"of_{sig.reason}")
        except Exception as e:  # noqa: BLE001
            return await self._event("error", {"error": str(e)})
        px = fill["price"]
        self.pos = {"side": sig.side, "qty": self.qty, "entry": px, "sl": px - sig.side * dist, "tp": px + sig.side * tp_dist, "reason": sig.reason}
        self.trades_today += 1
        await self._event("entry", {**self.pos, "order": fill, "paper": self.s.paper})

    async def _manage_position(self, ts, px):
        if not self.pos:
            return
        p = self.pos
        why = None
        if (px - p["sl"]) * p["side"] <= 0:
            why = "stop_loss"
        elif (px - p["tp"]) * p["side"] >= 0:
            why = "target"
        elif not self.simulated and ist_hhmm(ts) >= self.squareoff_at:
            why = "squareoff"
        if why:
            await self._exit(px, why)

    async def _exit(self, px, why):
        p = self.pos
        side = "SELL" if p["side"] > 0 else "BUY"
        try:
            fill = await self.broker.place_order(self.s.inst, side, p["qty"], px, tag=f"of_exit_{why}")
        except Exception as e:  # noqa: BLE001
            self.halted = f"exit order failed: {e}"  # fail safe: stop trading, surface loudly
            return await self._event("error", {"error": self.halted, "position_still_open": True})
        pnl = (fill["price"] - p["entry"]) * p["side"] * p["qty"] * self.mult
        self.realized += pnl
        self.pos = None
        self.cooldown = self.s.cooldown_bars
        await self._event("exit", {"reason": why, "price": fill["price"], "pnl": round(pnl, 2), "order": fill})
        if self.realized <= -self.s.max_daily_loss and not self.halted:
            self.halted = f"max daily loss hit ({self.realized:.0f})"
            await self._event("halt", {"reason": self.halted})

    async def flatten(self, why="manual"):
        if self.pos and self.last_price:
            await self._exit(self.last_price, why)

    async def _event(self, kind, data):
        e = {"type": "event", "kind": kind, "ts": time.time(), **data}
        self.log = (self.log + [e])[-200:]
        await self.broadcast(e)

    def status(self):
        return {"running": self.running, "paper": self.s.paper, "broker": self.broker.name, "simulated": self.simulated,
                "pos": self.pos, "pnl": self.pnl(self.last_price), "halted": self.halted, "last_price": self.last_price,
                "bars": self.bars[-30:], "log": self.log[-50:], "depth_ratio": self.depth_ratio, "feed": self.feed, "ticks": self.ticks}
