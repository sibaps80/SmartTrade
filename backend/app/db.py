"""MariaDB storage: candle cache + trade/event journal. Optional: if the DB is down, the app still works."""
import os
import warnings
import aiomysql
import pandas as pd

_pool = None
warnings.filterwarnings("ignore", message="Duplicate entry")   # INSERT IGNORE of a news URL we already have is normal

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
    """CREATE TABLE IF NOT EXISTS news_articles (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, url_hash CHAR(40) NOT NULL, url VARCHAR(1000) NOT NULL, feed_id VARCHAR(40) NOT NULL,
        publisher VARCHAR(80) NOT NULL, title VARCHAR(500) NOT NULL, summary TEXT, published_at DOUBLE NOT NULL, fetched_at DOUBLE NOT NULL,
        undated BOOLEAN NOT NULL DEFAULT 0, instruments VARCHAR(80) NOT NULL DEFAULT '', event_type VARCHAR(24) NOT NULL, significance SMALLINT NOT NULL,
        reliability SMALLINT NOT NULL, event_id BIGINT, raw MEDIUMTEXT, UNIQUE KEY (url_hash), KEY (published_at), KEY (event_id))""",
    """CREATE TABLE IF NOT EXISTS news_feeds (
        feed_id VARCHAR(40) PRIMARY KEY, name VARCHAR(80), url VARCHAR(500), last_checked DOUBLE, last_success DOUBLE, status VARCHAR(12),
        error VARCHAR(255), etag VARCHAR(255), last_modified VARCHAR(80), items INT DEFAULT 0, new_total INT DEFAULT 0, fails INT DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS opt_trades (
        u VARCHAR(16) NOT NULL, t DOUBLE NOT NULL, state VARCHAR(12) NOT NULL, doc JSON NOT NULL, PRIMARY KEY (u, t))""",
    """CREATE TABLE IF NOT EXISTS scan_entries (
        tf VARCHAR(3) NOT NULL, symbol VARCHAR(32) NOT NULL, t DOUBLE NOT NULL, side TINYINT NOT NULL, close DOUBLE, rsi DOUBLE, price DOUBLE, strength DOUBLE,
        provisional BOOLEAN NOT NULL DEFAULT 0, PRIMARY KEY (tf, symbol, t), KEY (tf, t))""",
    "CREATE TABLE IF NOT EXISTS scan_state (tf VARCHAR(3) PRIMARY KEY, doc JSON NOT NULL)",
    """CREATE TABLE IF NOT EXISTS scan_trades (
        tf VARCHAR(3) NOT NULL, symbol VARCHAR(32) NOT NULL, t DOUBLE NOT NULL, final BOOLEAN NOT NULL, doc JSON NOT NULL, PRIMARY KEY (tf, symbol, t))""",
    "ALTER TABLE scan_entries ADD COLUMN IF NOT EXISTS kind VARCHAR(5) NOT NULL DEFAULT 'ENTRY'",
    "ALTER TABLE scan_entries ADD COLUMN IF NOT EXISTS kavach BOOLEAN NOT NULL DEFAULT 0",
    # what each tick row can claim (see quality.py); rows recorded before these columns existed hold NULL = unknown
    """ALTER TABLE ticks ADD COLUMN IF NOT EXISTS kind CHAR(1) NULL, ADD COLUMN IF NOT EXISTS vq INT NULL, ADD COLUMN IF NOT EXISTS conf TINYINT UNSIGNED NULL,
        ADD COLUMN IF NOT EXISTS exch_ts BIGINT NULL, ADD COLUMN IF NOT EXISTS seq BIGINT NULL, ADD COLUMN IF NOT EXISTS cum_vol BIGINT NULL,
        ADD COLUMN IF NOT EXISTS prev_ts DOUBLE NULL""",
    "ALTER TABLE signal_checks ADD COLUMN IF NOT EXISTS rule VARCHAR(8)",
    "ALTER TABLE signal_checks ADD COLUMN IF NOT EXISTS note VARCHAR(255)",
    "ALTER TABLE signal_checks ADD COLUMN IF NOT EXISTS model_action VARCHAR(4)",   # NULL = older row, where action holds the model's answer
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
        await cur.executemany("INSERT INTO ticks (security_id, ts, price, qty, bid, ask, bid_qty, ask_qty, oi, kind, vq, conf, exch_ts, seq, cum_vol, prev_ts) "
                              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)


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


async def load_ticks(security_id: str, start: float, end: float, meta: bool = False) -> list[tuple]:
    """meta=True adds each row's kind and verified quantity (NULL for rows recorded before they existed); build_history reads them when present."""
    if not _pool:
        return []
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT ts,price,qty,bid,ask,bid_qty,ask_qty" + (",kind,vq" if meta else "") + " FROM ticks WHERE security_id=%s AND ts>=%s AND ts<%s ORDER BY ts", (security_id, start, end))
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
        await cur.execute("REPLACE INTO signal_checks (security_id,t,action,reasoning,verdict,model,ms,rule,note,model_action) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (security_id, t, r["action"], r["reasoning"], r["verdict"], r["model"], r["ms"], r["rule"], r["note"], r["model_action"]))


async def load_checks(security_id: str, start: float, end: float) -> dict:
    """signal time -> the rule verdict and the model's answer, for one contract and a time range.
    Rows from before model_action existed kept the model's answer in action; their rule action is HOLD on reject and otherwise the signal's side (None here)."""
    if not _pool:
        return {}
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT t,action,reasoning,verdict,model,ms,rule,note,model_action FROM signal_checks WHERE security_id=%s AND t>=%s AND t<%s",
                          (security_id, start, end))
        return {t: {"action": a if ma else "HOLD" if v == "reject" else None, "model_action": ma or a, "reasoning": rs, "verdict": v, "model": m, "ms": ms,
                    "rule": rl, "note": nt} for t, a, rs, v, m, ms, rl, nt, ma in await cur.fetchall()}


# ---------------- news ----------------
async def news_feed_load() -> dict:
    if not _pool:
        return {}
    async with _pool.acquire() as c, c.cursor(aiomysql.DictCursor) as cur:
        await cur.execute("SELECT * FROM news_feeds")
        return {r["feed_id"]: r for r in await cur.fetchall()}


async def news_feed_save(f: dict):
    if not _pool:
        return
    cols = ["feed_id", "name", "url", "last_checked", "last_success", "status", "error", "etag", "last_modified", "items", "new_total", "fails"]
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute(f"REPLACE INTO news_feeds ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))})", [f.get(k) for k in cols])


async def news_insert(a: dict) -> int | None:
    """Stores a new article; None if its URL is already stored."""
    if not _pool:
        return None
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute(
            "INSERT IGNORE INTO news_articles (url_hash,url,feed_id,publisher,title,summary,published_at,fetched_at,undated,instruments,event_type,significance,reliability,raw)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (a["url_hash"], a["url"], a["feed_id"], a["publisher"], a["title"], a["summary"], a["published_at"], a["fetched_at"], a["undated"],
             ",".join(a["instruments"]), a["event_type"], a["significance"], a["reliability"], a["raw"]))
        if not cur.rowcount:
            return None
        new_id = cur.lastrowid   # read before the next statement resets it
        await cur.execute("UPDATE news_articles SET event_id=%s WHERE id=%s", (a.get("event_id") or new_id, new_id))
        return new_id


async def news_recent(since: float, limit: int = 600, until: float | None = None) -> list[dict]:
    if not _pool:
        return []
    async with _pool.acquire() as c, c.cursor(aiomysql.DictCursor) as cur:
        await cur.execute("SELECT id,feed_id,publisher,title,summary,url,published_at,fetched_at,undated,instruments,event_type,significance,reliability,event_id "
                          "FROM news_articles WHERE published_at>=%s AND published_at<%s ORDER BY published_at DESC LIMIT %s", (since, until or 1e12, limit))
        return await cur.fetchall()


async def news_purge(before: float):
    if _pool:
        async with _pool.acquire() as c, c.cursor() as cur:
            await cur.execute("DELETE FROM news_articles WHERE published_at<%s", (before,))


# ---------------- option trades ----------------
async def opt_save(tr: dict):
    if not _pool:
        return
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("INSERT INTO opt_trades (u,t,state,doc) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE state=VALUES(state), doc=VALUES(doc)",
                          (tr["u"], tr["t"], tr["state"], json.dumps(tr)))


async def opt_load(since: float) -> list[dict]:
    if not _pool:
        return []
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT doc FROM opt_trades WHERE t>=%s ORDER BY t", (since,))
        return [json.loads(d) for (d,) in await cur.fetchall()]


# ---------------- stock scanner ----------------
async def save_scan(tf: str, st: dict, entries: list[dict], trades: dict[str, list[dict]]):
    """Keeps the latest result and adds new entries. A recorded entry keeps its values (only the KAVACH mark is refreshed), except a provisional one: it is judged again once its candle is final.
    Paper trades (by their key, kept in the tf column) that are not final are replaced by what this scan found."""
    if not _pool:
        return
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("REPLACE INTO scan_state VALUES (%s,%s)", (tf, json.dumps(st)))
        await cur.executemany("DELETE FROM scan_entries WHERE tf=%s AND symbol=%s AND provisional AND t<=%s", [(tf, r["symbol"], r["t"]) for r in st["rows"]])
        if entries:
            await cur.executemany("INSERT INTO scan_entries (tf,symbol,t,side,close,rsi,price,strength,provisional,kind,kavach) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                                  "ON DUPLICATE KEY UPDATE kavach=VALUES(kavach)",
                                  [(tf, e["symbol"], e["t"], e["side"], e["close"], e["rsi"], e["price"], e["strength"], e["provisional"], e["kind"], e["kavach"]) for e in entries])
        for key, found in trades.items():
            await cur.executemany("DELETE FROM scan_trades WHERE tf=%s AND symbol=%s AND NOT final", [(key, r["symbol"]) for r in st["rows"]])
            if found:
                await cur.executemany("REPLACE INTO scan_trades (tf,symbol,t,final,doc) VALUES (%s,%s,%s,%s,%s)", [(key, x["symbol"], x["t"], x["final"], json.dumps(x)) for x in found])


async def save_flow_trades(u: str, since: float, trades: list[dict]):
    """KAVACH + orderflow trades of one market from `since` on, replaced as a whole. Kept in scan_trades under the key KOF."""
    if not _pool:
        return
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("DELETE FROM scan_trades WHERE tf='KOF' AND symbol=%s AND t>=%s", (u, since))
        if trades:
            await cur.executemany("INSERT INTO scan_trades (tf,symbol,t,final,doc) VALUES ('KOF',%s,%s,%s,%s)", [(u, x["t"], x["result"] != "open", json.dumps(x)) for x in trades])


async def scan_trades(key: str) -> list[dict]:
    if not _pool:
        return []
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT doc FROM scan_trades WHERE tf=%s ORDER BY t DESC, symbol", (key,))
        return [json.loads(d) for (d,) in await cur.fetchall()]


async def load_scans() -> dict:
    if not _pool:
        return {}
    import json
    async with _pool.acquire() as c, c.cursor() as cur:
        await cur.execute("SELECT tf,doc FROM scan_state")
        return {tf: json.loads(d) for tf, d in await cur.fetchall()}


async def scan_entries(tf: str, since: float) -> list[dict]:
    if not _pool:
        return []
    async with _pool.acquire() as c, c.cursor(aiomysql.DictCursor) as cur:
        await cur.execute("SELECT symbol,t,side,close,rsi,price,strength,provisional,kind,kavach FROM scan_entries WHERE tf=%s AND t>=%s ORDER BY t DESC, symbol", (tf, since))
        return await cur.fetchall()
