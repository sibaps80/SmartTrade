import asyncio
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import httpx
import pandas as pd
import os
import time
from urllib.parse import quote
from fastapi.responses import RedirectResponse
from fastapi import Cookie, Depends, FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from . import advisor, config, db, instruments, optrade, scanner, signalmgr, tokenstore
from .backtest import data as btdata
from .backtest.engine import run_grid
from .backtest.strategies import STRATEGIES, COMMON
from .brokers import dhan as dhan_api, zerodha
from .brokers.dhan import DhanBroker
from .brokers.paper import PaperBroker
from .brokers.zerodha import KiteBroker
from .chain import ChainRecorder, ist
from .engine import Engine
from .feed import dhan_feed, simulator
from .orderflow import auction, footprint, kavach
from .news import collector as news_collector, rules as news_rules
from .orderflow.report import cost_r
from .orderflow.signals import OFConfig
from .recorder import Recorder, build_history
from .verify import compare

app = FastAPI(title="Smart Trader")


@app.on_event("startup")
async def _startup():
    await db.init()
    app.state.auto = asyncio.create_task(auto_start_loop())
    app.state.scan = asyncio.create_task(scan_loop())
    scanner.STATE.update(await db.load_scans())
    app.state.scanner = asyncio.create_task(scanner.loop())
    app.state.news = asyncio.create_task(news_collector.loop())
    options.load(await db.opt_load(time.time() - 2 * 86400))
    app.state.restore = asyncio.create_task(restore_login())
    app.state.options = asyncio.create_task(options_loop())
    if advisor.ENABLED:
        app.state.advisor = asyncio.create_task(advisor_loop())

SESSIONS: dict[str, dict] = {}   # sid -> {dhan:{client_id,token}|None, kite:{...}|None, demo:bool}
settings = config.load()
clients: set[WebSocket] = set()
engine: Engine | None = None
feed_task: asyncio.Task | None = None
recorder = Recorder()
options = optrade.OptionTrader(db.opt_save)
chain = ChainRecorder()
engine_day: str | None = None    # IST day the engine was started
stopped_day: str | None = None   # IST day the user pressed Stop: no auto-start again that day


async def broadcast(msg: dict):
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001
            clients.discard(ws)


def session(sid: str | None = Cookie(default=None, alias="sid")) -> dict:
    if not sid or sid not in SESSIONS:
        raise HTTPException(401, "not logged in")
    return SESSIONS[sid]


def new_session(resp: Response, data: dict):
    sid = secrets.token_urlsafe(24)
    SESSIONS[sid] = data
    resp.set_cookie("sid", sid, httponly=True, samesite="strict", max_age=86400)


# ---------------- auth ----------------
class DhanLogin(BaseModel):
    client_id: str
    access_token: str


@app.post("/api/auth/dhan")
async def login_dhan(b: DhanLogin, resp: Response):
    try:
        prof = await dhan_api.profile(b.access_token)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(401, f"Dhan rejected the token: {e}")
    new_session(resp, {"dhan": {"client_id": b.client_id, "token": b.access_token}, "kite": None, "demo": False})
    tokenstore.save(b.client_id, b.access_token)
    recorder.start(b.client_id, b.access_token)
    chain.start(b.client_id, b.access_token)
    refresh_feed({"client_id": b.client_id, "token": b.access_token})
    return {"ok": True, "profile": {k: prof.get(k) for k in ("dhanClientId", "tokenValidity", "activeSegment")}}


class DhanStart(BaseModel):
    email: str = ""
    client_id: str


PENDING: dict[str, dict] = {}   # state -> {client_id, created}; single use, 15 min


def _purge():
    now = time.time()
    for k in [k for k, v in PENDING.items() if now - v["created"] > 900]:
        PENDING.pop(k, None)


@app.post("/api/auth/dhan/start")
async def dhan_start(b: DhanStart, resp: Response):
    app_id, secret = os.environ.get("DHAN_APP_ID"), os.environ.get("DHAN_APP_SECRET")
    if not app_id or not secret:
        raise HTTPException(501, "DHAN_APP_ID / DHAN_APP_SECRET not configured on the server; use the access-token login instead")
    if not b.client_id.strip():
        raise HTTPException(400, "Dhan client ID is required")
    try:
        cid = await dhan_api.generate_consent(app_id, secret, b.client_id.strip())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    _purge()
    state = secrets.token_urlsafe(24)
    PENDING[state] = {"client_id": b.client_id.strip(), "created": time.time()}
    # Binds the Dhan redirect back to THIS browser (prevents signing you in as someone else's account)
    resp.set_cookie("dhan_state", state, httponly=True, samesite="lax", max_age=900)
    return {"url": dhan_api.consent_login_url(cid)}


def _login_error(msg: str) -> RedirectResponse:
    r = RedirectResponse("/#/login?error=" + quote(msg[:200]))
    r.delete_cookie("dhan_state")
    return r


@app.get("/api/auth/dhan/callback")
async def dhan_callback(tokenId: str, dhan_state: str | None = Cookie(default=None)):
    entry = PENDING.pop(dhan_state, None) if dhan_state else None   # single use
    if not entry or time.time() - entry["created"] > 900:
        return _login_error("This login link expired or was not started from this browser. Press Login with Dhan again.")
    try:
        d = await dhan_api.consume_consent(os.environ.get("DHAN_APP_ID", ""), os.environ.get("DHAN_APP_SECRET", ""), tokenId)
    except Exception as e:  # noqa: BLE001
        return _login_error(str(e))
    got = str(d.get("dhanClientId") or "")
    if got and got != entry["client_id"]:
        return _login_error("You signed in to Dhan as a different account than the Client ID entered.")
    resp = RedirectResponse("/#/dashboard")
    resp.delete_cookie("dhan_state")
    new_session(resp, {"dhan": {"client_id": got or entry["client_id"], "token": d["accessToken"]}, "kite": None, "demo": False})
    tokenstore.save(got or entry["client_id"], d["accessToken"])
    recorder.start(got or entry["client_id"], d["accessToken"])
    chain.start(got or entry["client_id"], d["accessToken"])
    refresh_feed({"client_id": got or entry["client_id"], "token": d["accessToken"]})
    return resp


async def restore_login():
    """After a restart: use the saved Dhan login if Dhan still accepts it, so recording resumes without anyone logging in."""
    d = tokenstore.load()
    for attempt in range(6):
        if not d:
            return
        try:
            await dhan_api.profile(d["token"])
            break
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (400, 401, 403):   # expired or revoked: the next login replaces it
                tokenstore.clear()
                print("saved Dhan login has expired: log in to resume recording", flush=True)
                return
        except Exception:  # noqa: BLE001  network trouble: try again shortly
            pass
        await asyncio.sleep(10)
    else:
        return
    SESSIONS[secrets.token_urlsafe(24)] = {"dhan": {"client_id": d["client_id"], "token": d["token"]}, "kite": None, "demo": False}   # nobody holds this key: only the background tasks use it
    recorder.start(d["client_id"], d["token"])
    chain.start(d["client_id"], d["token"])
    refresh_feed({"client_id": d["client_id"], "token": d["token"]})
    print("restored the saved Dhan login: recording resumed", flush=True)


DEMO = os.environ.get("DEMO_LOGIN", "off").lower() == "on"   # demo login needs no password: only for local development


@app.get("/api/auth/options")
async def auth_options():
    return {"demo": DEMO}


@app.post("/api/auth/demo")
async def login_demo(resp: Response):
    if not DEMO:
        raise HTTPException(403, "Demo mode is turned off on this server")
    new_session(resp, {"dhan": None, "kite": None, "demo": True})
    return {"ok": True}


@app.post("/api/auth/logout")
async def logout(resp: Response, sid: str | None = Cookie(default=None)):
    gone = SESSIONS.pop(sid, None)
    if gone and gone["dhan"]:   # logging out also forgets the saved login (and any restored session on the same token): nothing keeps trading rights without you
        tokenstore.clear()
        for k in [k for k, v in SESSIONS.items() if v["dhan"] and v["dhan"]["token"] == gone["dhan"]["token"]]:
            SESSIONS.pop(k)
    resp.delete_cookie("sid")
    return {"ok": True}


@app.get("/api/auth/me")
async def me(s: dict = Depends(session)):
    return {"dhan": bool(s["dhan"]), "kite": bool(s["kite"]), "demo": s["demo"]}


class KiteKeys(BaseModel):
    api_key: str
    api_secret: str


class KiteSession(KiteKeys):
    request_token: str


@app.post("/api/auth/kite/login-url")
async def kite_url(b: KiteKeys, s: dict = Depends(session)):
    return {"url": zerodha.login_url(b.api_key)}


@app.post("/api/auth/kite/session")
async def kite_session(b: KiteSession, s: dict = Depends(session)):
    try:
        tok = await zerodha.create_session(b.api_key, b.api_secret, b.request_token)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    s["kite"] = {"api_key": b.api_key, "access_token": tok}
    return {"ok": True}


# ---------------- settings ----------------
@app.get("/api/settings")
async def get_settings(s: dict = Depends(session)):
    return asdict(settings)


@app.put("/api/settings")
async def put_settings(body: dict, s: dict = Depends(session)):
    global settings
    if engine and engine.running:
        raise HTTPException(409, "stop the engine before changing settings")
    if body.get("paper") is False and body.get("confirm_live") != "LIVE":
        raise HTTPException(400, 'disabling paper trading requires confirm_live="LIVE"')
    body.pop("confirm_live", None)
    body.pop("options", None)   # option trading has its own endpoint (and its own LIVE confirmation)
    if "row_size" in body and not (isinstance(body["row_size"], (int, float)) and body["row_size"] > 0):
        raise HTTPException(400, "row_size must be a positive number")
    for k, v in body.items():
        if hasattr(settings, k):
            setattr(settings, k, v)
    settings.of = asdict(OFConfig(**{k: v for k, v in settings.of.items() if k in OFConfig.__dataclass_fields__}))
    config.save(settings)
    return asdict(settings)


@app.get("/api/instruments/catalog")
async def inst_catalog(s: dict = Depends(session)):
    try:
        return await instruments.catalog()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not load Dhan scrip master: {e}")


@app.get("/api/instruments/search")
async def inst_search(q: str, kind: str = "equity", s: dict = Depends(session)):
    if kind not in ("equity", "stock_future", "index"):
        raise HTTPException(400, "kind must be equity | stock_future | index")
    try:
        return await instruments.search(q, kind)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not load Dhan scrip master: {e}")


@app.get("/api/instruments/{underlying}")
async def get_instruments(underlying: str, s: dict = Depends(session)):
    if underlying.upper() not in ("NIFTY", "BANKNIFTY", "CRUDEOIL"):
        raise HTTPException(400, "NIFTY, BANKNIFTY or CRUDEOIL")
    try:
        return await instruments.futures(underlying)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not load Dhan scrip master: {e}")


# ---------------- engine ----------------
def pick_broker(s: dict):
    if settings.paper:
        return PaperBroker()
    if settings.broker == "zerodha":
        if not s["kite"]:
            raise HTTPException(400, "connect Zerodha Kite first")
        return KiteBroker(**s["kite"])
    if not s["dhan"]:
        raise HTTPException(400, "Dhan login required for live Dhan orders")
    return DhanBroker(s["dhan"]["client_id"], s["dhan"]["token"])


@app.post("/api/engine/start")
async def start(s: dict = Depends(session)):
    global stopped_day
    stopped_day = None
    return start_engine(s)


def start_engine(s: dict) -> dict:
    global engine, feed_task, engine_day
    if engine and engine.running:
        raise HTTPException(409, "already running")
    simulated = s["demo"] or not s["dhan"]
    if not simulated and not settings.inst.get("dhan_security_id"):
        raise HTTPException(400, "select an instrument first")
    if simulated and not settings.paper:
        raise HTTPException(400, "demo/simulated feed can only run in paper mode")
    async def bc(m):
        if m.get("type") == "event":
            await db.journal(m, settings.paper)
        elif m.get("type") == "bar" and not simulated:
            await db.save_bar(settings.inst["dhan_security_id"], settings.timeframe_sec, m["bar"])
        await broadcast(m)

    engine = Engine(settings, pick_broker(s), bc, simulated)
    engine.running = True
    engine_day = ist(time.time()).strftime("%Y-%m-%d")
    if simulated:
        feed_task = asyncio.create_task(simulator.run(engine.on_event, tick=settings.tick))
    else:
        feed_task = launch_feed(s["dhan"])
    return snapshot()


def launch_feed(d: dict) -> asyncio.Task:
    """Live feed for the engine. The recorder already holds one Dhan connection with every trade and the 5 best quotes of
    the four futures, so the engine listens to that. Dhan limits connections per account and drops extra ones.
    An instrument the recorder does not subscribe to gets its own connection."""
    sec = str(settings.inst["dhan_security_id"])
    if sec in recorder.info:
        return asyncio.create_task(recorder.follow(sec, engine.on_event))
    return asyncio.create_task(dhan_feed.run(d["client_id"], d["token"], sec, settings.inst["dhan_segment"], engine.on_event))


def refresh_feed(d: dict):
    """A new Dhan login gives a new token. A feed that holds its own connection must reconnect with it."""
    global feed_task
    if engine and engine.running and not engine.simulated and feed_task and not feed_task.done() \
            and str(settings.inst["dhan_security_id"]) not in recorder.info:
        feed_task.cancel()
        feed_task = launch_feed(d)


@app.post("/api/engine/stop")
async def stop(flatten: bool = True, s: dict = Depends(session)):
    global feed_task, stopped_day
    if engine and engine.running:
        stopped_day = ist(time.time()).strftime("%Y-%m-%d")
        if flatten:
            await engine.flatten("engine_stop")
        engine.running = False
    if feed_task:
        feed_task.cancel()
        feed_task = None
    return snapshot()


def snapshot() -> dict:
    base = engine.status() if engine else {"running": False, "paper": settings.paper}
    return {**base, "stopped_today": stopped_day == ist(time.time()).strftime("%Y-%m-%d")}


# ---- background scan: auction signals for every recorded market ---------
ROWS = {"NIFTY": 10, "BANKNIFTY": 10, "SENSEX": 20, "CRUDEOIL": 2, "NATURALGAS": 0.2}
SIGNALS: dict[str, dict] = {}   # underlying -> {security_id, symbol, row, signals}
_announced: set = set()
ADVICE_Q: asyncio.Queue = asyncio.Queue()
_queued: set = set()   # (security_id, signal time) already sent to the advisor, or waiting for it


async def advisor_loop():
    """One signal at a time to the local model; a failure is retried after a minute."""
    while True:
        u, sid, sig, bars = await ADVICE_Q.get()
        try:
            r = await advisor.ask(u, sig, bars)
            await db.save_check(sid, sig["t"], r)
            print(f"advisor {u} {sig['setup']} -> {r['verdict']} ({r['action']}; model said {r['model_action']}{'' if r['model_consistent'] else ', AGAINST THE RULES'}) {r['reasoning']} [{r['ms']} ms]", flush=True)
        except Exception as e:  # noqa: BLE001
            print("advisor:", type(e).__name__, e, flush=True)
            _queued.discard((sid, sig["t"]))
            await asyncio.sleep(60)


async def scan_signals():
    day = ist(time.time()).strftime("%Y-%m-%d")
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() - 19800
    cfg, tf = OFConfig(**settings.of), settings.timeframe_sec
    recorded, today = await db.recorded_days(), []
    for d in [d for d in recorded if d["day"] == day]:
        u = d["underlying"]
        row = settings.row_size if u == settings.underlying else ROWS[u]
        ticks = await db.load_ticks(d["security_id"], start, start + 86400, meta=footprint.STRICT)
        h = await asyncio.to_thread(build_history, ticks, tf, row, cfg.imb_ratio, cfg.min_level_vol)
        sigs = await asyncio.to_thread(auction.run, h["bars"], row, tf, cfg, time.time(), auction.SESSIONS.get(u), auction.OPENS.get(u), u in auction.TRAIL_MARKETS)
        auction.mark_points(sigs, h["bars"], tf, u)
        now = time.time()
        by_t, stale = {b["t"]: b for b in h["bars"]}, recorder.q.stale(d["security_id"], u, now)
        prov = []
        if signalmgr.PROVISIONAL:   # the candle still forming, judged by the same rules; kept apart, never traded
            run = lambda at: auction.run(h["bars"], row, tf, cfg, at, auction.SESSIONS.get(u), auction.OPENS.get(u), u in auction.TRAIL_MARKETS)
            prov = await asyncio.to_thread(signalmgr.provisional, h["bars"], tf, now, run)
        gate = (lambda x: signalmgr.block_reason(stale, by_t[x["t"]].get("coverage"))) if signalmgr.GATE else None
        for kind, sid in signalmgr.BOOK.update(d["security_id"], sigs, prov, now, gate):
            if kind != "confirmed":
                print(f"signal {kind} {sid}", flush=True)
        checks = await db.load_checks(d["security_id"], start, start + 86400)
        for x in sigs:
            if x["t"] in checks:
                x["ai"] = checks[x["t"]]
            elif advisor.ENABLED and (d["security_id"], x["t"]) not in _queued:  # new signal: ask the local model once
                _queued.add((d["security_id"], x["t"]))
                ADVICE_Q.put_nowait((u, d["security_id"], x, [b for b in h["bars"] if b["t"] <= x["t"]][-40:]))  # the continuation rules look back 6 candles and a median
        b5 = h["bars"] if tf == FLOW_TF else (await asyncio.to_thread(build_history, ticks, FLOW_TF, row, cfg.imb_ratio, cfg.min_level_vol))["bars"]
        if tf == FLOW_TF:
            kavach.tag(sigs, await earlier_bars(u, day, recorded, cfg) + b5)   # information only: nothing that trades reads it
        SIGNALS[u] = {"security_id": d["security_id"], "symbol": d["symbol"], "row": row, "signals": sigs, "provisional": prov}
        for x in sigs:
            for k, w in enumerate(x.get("warn", [])):
                if (u, x["t"], k) not in _announced:
                    _announced.add((u, x["t"], k))
                    print(f"warning {u} {'BUY' if x['side'] > 0 else 'SELL'} {x['setup']}: {w['why']} ({w['r']}R)", flush=True)
            if (u, x["t"]) not in _announced:
                _announced.add((u, x["t"]))
                print(f"signal {u} {'BUY' if x['side'] > 0 else 'SELL'} {x['setup']} @ {x['entry']}", flush=True)
        if u != "SENSEX":   # its future trades too thinly for the delta of three candles to mean much
            today.append((u, b5))
    for u, bars in today:   # last, so that it can never hold up the signals above
        await scan_flow(u, start, await earlier_bars(u, day, recorded, cfg), bars)


# ---- KAVACH + orderflow: watched on paper only. It is kept out of SIGNALS, which is what the option trades and the advisor read. ----
FLOW_TF = 300                       # the only candle size it was tested on
_warm: dict[str, tuple] = {}        # underlying -> (day, candles of the sessions before it)


async def earlier_bars(u: str, day: str, recorded: list[dict], cfg: OFConfig) -> list[dict]:
    """The three sessions before `day`: KAVACH's trend and ATR carry over from them. Read once a day."""
    if _warm.get(u, ("",))[0] != day:
        old = []
        for d in sorted((d for d in recorded if d["underlying"] == u and d["day"] < day), key=lambda d: d["day"])[-3:]:
            t0 = datetime.strptime(d["day"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() - 19800
            ticks = await db.load_ticks(d["security_id"], t0, t0 + 86400, meta=footprint.STRICT)
            old += (await asyncio.to_thread(build_history, ticks, FLOW_TF, ROWS[u], cfg.imb_ratio, cfg.min_level_vol))["bars"]
        _warm[u] = (day, [{k: b.get(k) for k in ("t", "o", "h", "l", "c", "volume", "delta", "coverage")} for b in old])
    return _warm[u][1]


async def scan_flow(u: str, start: float, earlier: list[dict], bars: list[dict]):
    closed = [b for b in bars if b["t"] + FLOW_TF <= time.time()]
    hours = kavach.MCX_HOURS if u in auction.TRAIL_MARKETS else {}
    trades = await asyncio.to_thread(kavach.with_flow, earlier + closed, FLOW_TF, kavach.KavachCfg(**hours))
    await db.save_flow_trades(u, start, [{**x, "u": u, "net": round(x["r"] - cost_r(x, u), 2)} for x in trades if x["t"] >= start])


async def scan_loop():
    while True:
        try:
            await scan_signals()
        except Exception as e:  # noqa: BLE001
            print("signal scan:", type(e).__name__, e, flush=True)
        await asyncio.sleep(30)


# ---- option trades on signals ----
async def options_loop():
    while True:
        try:
            d = next((x["dhan"] for x in reversed(list(SESSIONS.values())) if x["dhan"]), None)   # latest Dhan login: prices and orders
            await options.step(settings.options, SIGNALS, optrade.DhanIO(d["client_id"], d["token"]) if d else None, time.time(), settings.timeframe_sec)
        except Exception as e:  # noqa: BLE001
            print("option trades:", type(e).__name__, e, flush=True)
        await asyncio.sleep(5)


@app.put("/api/options/settings")
async def put_option_settings(body: dict, s: dict = Depends(session)):
    try:
        new = optrade.validate(body, settings.options)
    except ValueError as e:
        raise HTTPException(400, str(e))
    live = optrade.newly_live(settings.options, new)
    if live and body.get("confirm_live") != "LIVE":
        raise HTTPException(400, f'real option orders for {", ".join(live)} need confirm_live="LIVE"')
    settings.options = new
    config.save(settings)
    return new


@app.get("/api/options/trades")
async def option_trades(days: int = 2, s: dict = Depends(session)):
    since = time.time() - days * 86400
    rows = sorted((t for t in options.trades.values() if t["t"] >= since), key=lambda t: t["t"], reverse=True)
    managed = any(x["dhan"] for x in SESSIONS.values())
    return {"trades": rows, "managed": managed, "unmanaged_live": [] if managed else [t["symbol"] for t in options.unmanaged()], "errors": options.errors}


# ---- news (phase 1-2: feeds, tags, event groups, priority score; no model yet) ----
@app.get("/api/news")
async def get_news(instrument: str = "", min_score: int = 0, hours: int = 24, limit: int = 100, start: float = 0, end: float = 0, s: dict = Depends(session)):
    """Newest first, one row per event (the earliest article stands for it; `publishers` counts who reported it).
    The score is computed now, so it falls as the news ages. With `start` (and `end`, default a day later) it is the history of that period
    for the chart, and each score is the one the news had when it came out."""
    if instrument and instrument.upper() not in news_rules.INSTRUMENTS:
        raise HTTPException(400, "instrument must be " + ", ".join(news_rules.INSTRUMENTS))
    now = time.time()
    rows = await db.news_recent(start, 3000, end or start + 86400) if start else await db.news_recent(now - min(max(hours, 1), 168) * 3600, 1500)
    events: dict[int, list] = {}
    for r in rows:
        events.setdefault(r["event_id"], []).append(r)
    out = []
    for arts in events.values():
        first = min(arts, key=lambda r: r["published_at"])
        ins = sorted({i for r in arts for i in r["instruments"].split(",") if i})
        if not ins or (instrument and instrument.upper() not in ins):
            continue
        pubs = len({r["publisher"] for r in arts})
        sc = news_rules.score(max(r["significance"] for r in arts), max(r["reliability"] for r in arts), (0 if start else now - first["published_at"]), pubs)
        if sc >= min_score:
            out.append({"event_id": first["event_id"], "t": first["published_at"], "title": first["title"], "url": first["url"], "publisher": first["publisher"],
                        "publishers": pubs, "articles": len(arts), "instruments": ins, "event_type": first["event_type"], "undated": bool(first["undated"]),
                        "score": sc, "band": news_rules.band(sc), "summary": first["summary"][:300]})
    return sorted(out, key=lambda x: -x["t"])[:min(max(limit, 1), 300)]


@app.get("/api/news/feeds")
async def news_feeds(s: dict = Depends(session)):
    return [{"id": f["id"], "name": f["name"], "enabled": f.get("enabled", True), **{k: news_collector.state.get(f["id"], {}).get(k) for k in ("status", "error", "last_success", "last_checked", "items", "new_total", "fails")}}
            for f in (news_collector.cfg or news_collector.load_config())["feeds"]]


@app.get("/api/signals")
async def get_signals(s: dict = Depends(session)):
    return SIGNALS


@app.get("/api/signals/kavach")
async def get_flow_trades(s: dict = Depends(session)):
    return await db.scan_trades("KOF")


# ---- automatic start at 09:00 IST (paper mode only) -------------------
def auto_start_day(ts: float, underlying: str) -> str | None:
    """Today's IST date if the engine should be running now, else None."""
    t = ist(ts)
    end = "23:55" if underlying == "CRUDEOIL" else "15:30"
    return t.strftime("%Y-%m-%d") if t.weekday() < 5 and "09:00" <= t.strftime("%H:%M") < end else None


async def auto_start():
    day = auto_start_day(time.time(), settings.underlying)
    if not day or not settings.paper or stopped_day == day:
        return
    if engine and engine.running and not engine.simulated and engine_day == day:
        return
    s = next((x for x in reversed(list(SESSIONS.values())) if x["dhan"]), None)  # latest Dhan login
    if not s:
        return
    futs = await instruments.futures(settings.underlying)
    if futs and settings.inst.get("dhan_security_id") not in [f["dhan_security_id"] for f in futs]:  # expired: roll on
        f = futs[0]
        settings.lot_size, settings.multiplier, settings.tick = f["lot_size"], f["multiplier"], f["tick"]
        settings.inst = {"instrument": f["instrument_name"], **{k: f[k] for k in ("dhan_security_id", "dhan_segment", "kite_symbol", "kite_exchange")}}
        config.save(settings)
    if engine and engine.running:  # yesterday's run or a demo run
        await engine.flatten("new_day")
        engine.running = False
        feed_task.cancel()
    start_engine(s)
    print(f"engine auto-started: {settings.underlying} (paper)", flush=True)


async def auto_start_loop():
    while True:
        try:
            await auto_start()
        except Exception as e:  # noqa: BLE001
            print("auto-start:", type(e).__name__, e, flush=True)
        await asyncio.sleep(20)


@app.post("/api/engine/flatten")
async def flatten(s: dict = Depends(session)):
    if engine:
        await engine.flatten("manual")
    return snapshot()


@app.get("/api/engine/status")
async def status(s: dict = Depends(session)):
    return snapshot()


@app.get("/api/journal")
async def get_journal(s: dict = Depends(session)):
    return await db.recent_journal()


@app.get("/api/engine/verify")
async def verify_data(s: dict = Depends(session)):
    """Compare today's recorded footprint bars with Dhan's official candles."""
    if not s["dhan"]:
        raise HTTPException(400, "Dhan login required")
    sec, tf = settings.inst.get("dhan_security_id"), settings.timeframe_sec
    midnight_ist = int((time.time() + 19800) // 86400 * 86400 - 19800)
    bars = await db.load_bars(sec, tf, midnight_ist)
    if not bars:
        raise HTTPException(404, "no recorded bars yet: let the engine run for at least two full bars")
    day = datetime.utcfromtimestamp(midnight_ist + 19800).strftime("%Y-%m-%d")
    try:
        r = await dhan_api.intraday_history(s["dhan"]["client_id"], s["dhan"]["token"], sec, settings.inst["dhan_segment"],
                                            settings.inst.get("instrument", "FUTIDX"), 1,
                                            f"{day} 09:00:00", f"{day} 23:59:00")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Dhan history request failed: {type(e).__name__}")
    m1 = pd.DataFrame({k: r.get(k, []) for k in ("open", "high", "low", "close", "volume")}).assign(ts=r.get("timestamp", []))
    return compare(bars, m1, tf, settings.tick)


@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    if ws.cookies.get("sid") not in SESSIONS:
        await ws.close(code=4401)
        return
    await ws.accept()
    clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)


# ---------------- recorded history ----------------
@app.get("/api/recorder/status")
async def recorder_status(s: dict = Depends(session)):
    return {**recorder.status(), "chain": chain.status()}


@app.get("/api/history/days")
async def history_days(s: dict = Depends(session)):
    return await db.recorded_days()


@app.get("/api/history/bars")
async def history_bars(security_id: str, day: str, tf: int = 300, row: float = 10.0, u: str = "", s: dict = Depends(session)):
    if tf not in (60, 180, 300, 900) or row <= 0:
        raise HTTPException(400, "tf must be 60, 180, 300 or 900 and row must be positive")
    try:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() - 19800  # IST midnight
    except ValueError:
        raise HTTPException(400, "day must be YYYY-MM-DD")
    ticks = await db.load_ticks(security_id, start, start + 86400, meta=footprint.STRICT)
    cfg = OFConfig(**settings.of)
    def build():
        h = build_history(ticks, tf, row, cfg.imb_ratio, cfg.min_level_vol)
        sigs = auction.run(h["bars"], row, tf, cfg, time.time(), auction.SESSIONS.get(u), auction.OPENS.get(u), u in auction.TRAIL_MARKETS)
        auction.mark_points(sigs, h["bars"], tf, u)
        return {**h, "signals": sigs}
    out = await asyncio.to_thread(build)
    checks = await db.load_checks(security_id, start, start + 86400)
    for x in out["signals"]:
        if x["t"] in checks:
            x["ai"] = checks[x["t"]]
    return out


# ---------------- stock scanner ----------------
@app.get("/api/scanner")
async def scan_result(s: dict = Depends(session)):
    return scanner.STATE.get(scanner.KEY)


@app.get("/api/scanner/history")
async def scan_history(days: int = 60, s: dict = Depends(session)):
    return await db.scan_entries(scanner.KEY, time.time() - days * 86400)


@app.get("/api/scanner/trades")
async def scan_trades(s: dict = Depends(session)):
    return [x for key in scanner.trade_keys() for x in await db.scan_trades(key)]


@app.post("/api/scanner")
async def scan_start(s: dict = Depends(session)):
    if not s["dhan"]:
        raise HTTPException(400, "Dhan login required to scan")
    if not scanner.start(s["dhan"]):
        raise HTTPException(409, "a scan is already running")
    return scanner.STATE[scanner.KEY]


# ---------------- backtest ----------------
class BacktestReq(BaseModel):
    strategy: str
    grid: dict = {}
    source: str = "synthetic"      # synthetic | dhan
    security_id: str = ""
    segment: str = "NSE_FNO"
    instrument: str = "FUTIDX"
    interval: int = 5
    days: int = 30
    qty: int = 75
    cost: float = 0.0


@app.get("/api/backtest/strategies")
async def strategies(s: dict = Depends(session)):
    return {"strategies": {k: {"label": v["label"], "params": v["params"]} for k, v in STRATEGIES.items()}, "common": COMMON}


async def load_candles(b: BacktestReq, s: dict) -> pd.DataFrame:
    if b.source == "synthetic":
        return btdata.synthetic(b.days, b.interval)
    if not s["dhan"]:
        raise HTTPException(400, "Dhan login required for historical data")
    to = datetime.now()
    start = to - timedelta(days=b.days)
    cached = await db.load_candles(b.security_id, b.segment, b.interval, start, to)
    # Cache hit if it already covers the window (within 4 days tolerance for weekends/holidays)
    if not cached.empty and cached.index[0] <= start + timedelta(days=4) and cached.index[-1] >= to - timedelta(days=4):
        return cached
    frames, cur = [], start
    while cur < to:
        end = min(cur + timedelta(days=30), to)
        r = await dhan_api.intraday_history(s["dhan"]["client_id"], s["dhan"]["token"], b.security_id, b.segment,
                                            b.instrument, b.interval, cur.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"))
        if r.get("close"):
            frames.append(pd.DataFrame({k: r[k] for k in ("open", "high", "low", "close", "volume")}).assign(ts=r["timestamp"]))
        cur = end
    if not frames:
        raise HTTPException(404, "no candles returned")
    df = pd.concat(frames).drop_duplicates("ts").sort_values("ts")
    df.index = pd.to_datetime(df["ts"], unit="s") + pd.Timedelta(hours=5, minutes=30)  # epoch -> IST wall clock
    df = df.drop(columns="ts")
    await db.save_candles(b.security_id, b.segment, b.interval, df)
    return df


@app.post("/api/backtest/run")
async def backtest(b: BacktestReq, s: dict = Depends(session)):
    try:
        df = await load_candles(b, s)
    except httpx.HTTPStatusError as e:
        raise HTTPException(502, f"Dhan history request failed: {e.response.status_code} {e.response.text[:200]}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"could not reach Dhan: {type(e).__name__}")
    try:
        res = await asyncio.to_thread(run_grid, df, b.strategy, b.grid, b.qty, b.cost,
                                      squareoff_minute=23 * 60 + 15 if b.segment == "MCX_COMM" else 15 * 60 + 15)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"candles": len(df), "from": df.index[0].isoformat(), "to": df.index[-1].isoformat(), "combos": len(res), "results": res}
