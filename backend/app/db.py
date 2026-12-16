"""MariaDB storage: candle cache + trade/event journal. Optional: if the DB is down, the app still works."""
import os
import aiomysql
import pandas as pd

_pool = None

DDL = [
    """CREATE TABLE IF NOT EXISTS candles (
        security_id VARCHAR(20) NOT NULL, segment VARCHAR(16) NOT NULL, interval_min SMALLINT NOT NULL,
        ts DATETIME NOT NULL, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT,
        PRIMARY KEY (security_id, segment, interval_min, ts))""",
    """CREATE TABLE IF NOT EXISTS fp_bars (
        security_id VARCHAR(20) NOT NULL, tf INT NOT NULL, t BIGINT NOT NULL, payload JSON NOT NULL,
        PRIMARY KEY (security_id, tf, t))""",
    """CREATE TABLE IF NOT EXISTS journal (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, ts DOUBLE NOT NULL, kind VARCHAR(16) NOT NULL,
        paper BOOLEAN NOT NULL, payload JSON NOT NULL, KEY (ts))""",
    """CREATE TABLE IF NOT EXISTS ticks (
        security_id VARCHAR(20) NOT NULL, ts DOUBLE NOT NULL, price DOUBLE NOT NULL, qty INT NOT NULL,
        bid DOUBLE, ask DOUBLE, bid_qty INT, ask_qty INT, oi INT, KEY (security_id, ts))""",
    """CREATE TABLE IF NOT EXISTS rec_contracts (
        day DATE NOT NULL, underlying VARCHAR(16) NOT NULL, security_id VARCHAR(20) NOT NULL, symbol VARCHAR(48) NOT NULL,
        PRIMARY KEY (day, underlying))""",
    """CREATE TABLE IF NOT EXISTS option_chain (
        underlying VARCHAR(16) NOT NULL, ts DOUBLE NOT NULL, expiry DATE NOT NULL, strike DOUBLE NOT NULL, opt CHAR(2) NOT NULL,
        spot DOUBLE, ltp DOUBLE, oi BIGINT, prev_oi BIGINT, volume BIGINT, iv DOUBLE, delta DOUBLE,
        bid DOUBLE, ask DOUBLE, bid_qty INT, ask_qty INT, KEY (underlying, ts))""",
    """CREATE TABLE IF NOT EXISTS signal_checks (
        security_id VARCHAR(20) NOT NULL, t DOUBLE NOT NULL, action VARCHAR(4) NOT NULL, confidence INT, reasoning VARCHAR(255),
        verdict VARCHAR(8) NOT NULL, model VARCHAR(64), ms INT, PRIMARY KEY (security_id, t))""",
    "ALTER TABLE signal_checks ADD COLUMN IF NOT EXISTS rule VARCHAR(8)",
    "ALTER TABLE signal_checks ADD COLUMN IF NOT EXISTS note VARCHAR(255)",
]


async def init():
    global _pool
    try:
        _pool = await aiomysql.create_pool(host=os.environ.get("DB_HOST", "db"), user="trader", db="smarttrader",
                                           password=os.environ.get("DB_PASSWORD", "trader_pw"), autocommit=True, minsize=1, maxsize=5)
        async with _pool.acquire() as c, c.cursor() as cur:
            for q in DDL:
                await cur.execute(q)
    except Exception as e:  # noqa: BLE001
        _pool = None
        print("DB unavailable, running without persistence:", e)


async def save_candles(security_id, segment, interval, df: pd.DataFrame):
    if not _pool or df.empty:
        return
    rows = [(security_id, segment, interval, ts.to_pydatetime(), r.open, r.high, r.low, r.close, int(r.volume)) for ts, r in df.iterrows()]
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.executemany("REPLACE INTO candles VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)


async def load_candles(security_id, segment, interval, start, end) -> pd.DataFrame:
    if not _pool:
        return pd.DataFrame()
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT ts,open,high,low,close,volume FROM candles WHERE security_id=%s AND segment=%s AND interval_min=%s AND ts BETWEEN %s AND %s ORDER BY ts",
                          (security_id, segment, interval, start, end))
        rows = await cur.fetchall()
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).set_index("ts")


async def journal(ev: dict, paper: bool):
    if not _pool:
        return
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("INSERT INTO journal (ts,kind,paper,payload) VALUES (%s,%s,%s,%s)",
                          (ev["ts"], ev["kind"], paper, json.dumps(ev, default=str)))


async def recent_journal(limit=200):
    if not _pool:
        return []
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT payload FROM journal ORDER BY id DESC LIMIT %s", (limit,))
        return [json.loads(r[0]) for r in await cur.fetchall()]


async def save_bar(security_id: str, tf: int, bar: dict):
    if not _pool:
        return
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("REPLACE INTO fp_bars VALUES (%s,%s,%s,%s)", (security_id, tf, bar["t"], json.dumps(bar)))


async def load_bars(security_id: str, tf: int, since: int) -> list[dict]:
    if not _pool:
        return []
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT payload FROM fp_bars WHERE security_id=%s AND tf=%s AND t>=%s ORDER BY t", (security_id, tf, since))
        return [json.loads(r[0]) for r in await cur.fetchall()]


async def save_ticks(rows: list[tuple]):
    if not _pool:
        raise RuntimeError("database not connected")
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.executemany("INSERT INTO ticks VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)


async def save_contracts(rows: list[tuple]):
    if not _pool or not rows:
        return
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.executemany("REPLACE INTO rec_contracts VALUES (%s,%s,%s,%s)", rows)


async def recorded_days() -> list[dict]:
    if not _pool:
        return []
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT day,underlying,security_id,symbol FROM rec_contracts ORDER BY day DESC, underlying")
        return [{"day": str(d), "underlying": u, "security_id": s, "symbol": y} for d, u, s, y in await cur.fetchall()]


async def load_ticks(security_id: str, start: float, end: float) -> list[tuple]:
    if not _pool:
        return []
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT ts,price,qty,bid,ask,bid_qty,ask_qty FROM ticks WHERE security_id=%s AND ts>=%s AND ts<%s ORDER BY ts", (security_id, start, end))
        return await cur.fetchall()


async def save_chain(rows: list[tuple]):
    if not _pool:
        raise RuntimeError("database not connected")
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.executemany("INSERT INTO option_chain VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)


async def save_check(security_id: str, t: float, r: dict):
    if not _pool:
        raise RuntimeError("database not connected")
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("REPLACE INTO signal_checks (security_id,t,action,reasoning,verdict,model,ms,rule,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (security_id, t, r["action"], r["reasoning"], r["verdict"], r["model"], r["ms"], r["rule"], r["note"]))


async def load_checks(security_id: str, start: float, end: float) -> dict:
    """signal time -> the model's verdict, for one contract and a time range."""
    if not _pool:
        return {}
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT t,action,reasoning,verdict,model,ms,rule,note FROM signal_checks WHERE security_id=%s AND t>=%s AND t<%s",
                          (security_id, start, end))
        return {t: {"action": a, "reasoning": rs, "verdict": v, "model": m, "ms": ms, "rule": rl, "note": nt} for t, a, rs, v, m, ms, rl, nt in await cur.fetchall()}
