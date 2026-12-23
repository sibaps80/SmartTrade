"""Collects financial news from RSS feeds every few minutes, independent of the dashboard and of any model.
Feeds are listed in feeds.json (or $DATA_DIR/news_feeds.json, which wins if it exists). Articles are stored with their original
publication time and the time we fetched them, de-duplicated by URL, and grouped by event when different publishers report the same thing."""
import asyncio
import calendar
import hashlib
import html
import json
import os
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx

from .. import db
from . import rules

HERE = os.path.dirname(__file__)
UA = "Mozilla/5.0 (compatible; SmartTraderNews/1.0)"
MAX_BYTES = 3_000_000
TRACKING = {"fbclid", "gclid", "cmpid", "ref", "ocid"}   # plus anything starting utm_
HAS_TZ = re.compile(r"(?:Z|GMT|UTC|[A-Z]{2,4}|[+-]\d{2}:?\d{2})\s*$")

state: dict[str, dict] = {}   # feed id -> status row (also saved in news_feeds)
cfg: dict = {}


def load_config() -> dict:
    path = os.path.join(os.environ.get("DATA_DIR", "/data"), "news_feeds.json")
    if not os.path.exists(path):
        path = os.path.join(HERE, "feeds.json")
    return json.load(open(path, encoding="utf-8"))


def clean(text: str, limit: int) -> str:
    """Feed text is untrusted: no tags, no entities, one line of whitespace."""
    text = html.unescape(re.sub(r"<[^>]*>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def canonical_url(url: str) -> str | None:
    p = urlsplit((url or "").strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not (k.lower().startswith("utm_") or k.lower() in TRACKING)]
    return urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/") or "/", urlencode(q), ""))


def published_at(e, feed: dict, now: float) -> tuple[float, bool]:
    """(UTC epoch, undated). Times with no zone are read in the feed's own zone; a time in the future is clamped to now."""
    raw = e.get("published") or e.get("updated") or ""
    st = e.get("published_parsed") or e.get("updated_parsed")
    if st:
        ts = float(calendar.timegm(st))
    else:  # feedparser cannot read a time without a zone; the mail-style parser can
        try:
            d = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return now, True
        ts = d.replace(tzinfo=timezone.utc).timestamp() if d.tzinfo is None else d.timestamp()
    if feed.get("naive_tz_offset") and not HAS_TZ.search(raw):
        ts -= feed["naive_tz_offset"]
    return min(ts, now), False


def parse_feed(content: bytes, feed: dict, now: float, max_age_days: float = 3) -> list[dict]:
    """Articles from one feed's XML: bad or too-old entries are skipped; a broken feed gives an empty list."""
    return parse_entries(feedparser.parse(content).entries, feed, now, max_age_days)


def parse_entries(entries, feed: dict, now: float, max_age_days: float = 3) -> list[dict]:
    out = []
    for e in entries:
        url = canonical_url(e.get("link", ""))
        title = clean(e.get("title", ""), 500)
        if not url or not title:
            continue
        publisher = feed["name"]
        if feed.get("google"):  # "Headline - Publisher": the real publisher is the part after the last dash
            src = (e.get("source") or {}).get("title") or (title.rsplit(" - ", 1)[1] if " - " in title else "")
            if src:
                publisher = clean(src, 80)
            title = title.rsplit(" - ", 1)[0] if " - " in title else title
        ts, undated = published_at(e, feed, now)
        if not undated and now - ts > max_age_days * 86400:
            continue
        summary = clean(e.get("summary", ""), 1000)
        ins, kind, sig = rules.tag(title)
        out.append({"url_hash": hashlib.sha1(url.encode()).hexdigest(), "url": url[:1000], "feed_id": feed["id"], "publisher": publisher[:80],
                    "title": title, "summary": summary, "published_at": ts, "fetched_at": now, "undated": undated,
                    "instruments": ins, "event_type": kind, "significance": sig, "reliability": feed.get("reliability", 60),
                    "raw": json.dumps({k: str(v)[:2000] for k, v in e.items() if k in ("title", "link", "summary", "published", "updated", "id", "source")})})
    return out


async def fetch(client: httpx.AsyncClient, feed: dict, st: dict) -> bytes | None:
    """The feed's bytes, or None when it has not changed (304). Raises on errors."""
    h = {"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
    if st.get("etag"):
        h["If-None-Match"] = st["etag"]
    if st.get("last_modified"):
        h["If-Modified-Since"] = st["last_modified"]
    r = await client.get(feed["url"], headers=h)
    if r.status_code == 304:
        return None
    r.raise_for_status()
    if len(r.content) > MAX_BYTES:
        raise ValueError("feed too large")
    st["etag"], st["last_modified"] = r.headers.get("etag"), r.headers.get("last-modified")
    return r.content


def link_to_events(a: dict, recent: list[dict]):
    """Sets a["event_id"] when a recent article from a different headline reports the same event."""
    toks = rules.signature(a["title"])
    for r in recent:
        if r["id"] and abs(a["published_at"] - r["t"]) <= 8 * 3600 and rules.same_event(toks, r["toks"]) and (set(a["instruments"]) & set(r["instruments"]) or not a["instruments"] and not r["instruments"]):
            a["event_id"] = r["event_id"]
            return


async def poll_feed(client, feed: dict, now: float, max_age_days: float, recent: list[dict]) -> int:
    """One check of one feed; returns the number of new articles. Failures are recorded on the feed, never raised."""
    st = state.setdefault(feed["id"], {"feed_id": feed["id"], "fails": 0, "items": 0, "new_total": 0})
    st.update(name=feed["name"], url=feed["url"], last_checked=now)
    try:
        content = await fetch(client, feed, st)
        new = 0
        if content is not None:
            d = feedparser.parse(content)
            if not d.entries and not d.feed.get("title"):   # a real feed has items or at least a title
                raise ValueError("not a valid feed")
            arts = parse_entries(d.entries, feed, now, max_age_days)
            st["items"] = len(arts)
            for a in sorted(arts, key=lambda x: x["published_at"]):
                link_to_events(a, recent)
                a["id"] = await db.news_insert(a)
                if a["id"]:
                    new += 1
                    recent.append({"id": a["id"], "event_id": a.get("event_id") or a["id"], "toks": rules.signature(a["title"]), "t": a["published_at"], "instruments": a["instruments"]})
                    a["event_id"] = a.get("event_id") or a["id"]
        st.update(status="ok", error=None, last_success=now, fails=0, new_total=st["new_total"] + new)
        return new
    except Exception as e:  # noqa: BLE001
        st.update(status="error", error=f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:250], fails=st["fails"] + 1)
        return 0
    finally:
        await db.news_feed_save(st)


def due(feed: dict, now: float, default: float) -> bool:
    st = state.get(feed["id"])
    if not st or not st.get("last_checked"):
        return True
    wait = feed.get("poll_seconds", default) * 2 ** min(st.get("fails", 0), 4)   # a failing feed is asked less and less often
    return now - st["last_checked"] >= min(wait, 1800)


async def poll_once(client, now: float | None = None) -> int:
    global cfg
    now = now or time.time()
    cfg = cfg or load_config()
    feeds = [f for f in cfg["feeds"] if f.get("enabled", True) and due(f, now, cfg.get("poll_seconds", 150))]
    if not feeds:
        return 0
    rows = await db.news_recent(now - 12 * 3600)
    recent = [{"id": r["id"], "event_id": r["event_id"], "toks": rules.signature(r["title"]), "t": r["published_at"], "instruments": [x for x in r["instruments"].split(",") if x]} for r in rows]
    sem = asyncio.Semaphore(4)

    async def one(f):
        async with sem:
            return await poll_feed(client, f, now, cfg.get("max_age_days", 3), recent)
    return sum(await asyncio.gather(*(one(f) for f in feeds)))


async def loop():
    """Started with the app. The first thing it does is read each feed's last state back, so a restart does not re-fetch everything."""
    global cfg
    for _ in range(30):  # wait for the database
        if db._pool:
            break
        await asyncio.sleep(2)
    cfg = load_config()
    state.update({k: {**v, "fails": v.get("fails") or 0, "items": v.get("items") or 0, "new_total": v.get("new_total") or 0} for k, v in (await db.news_feed_load()).items()})
    last_purge = 0.0
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0), follow_redirects=True, max_redirects=3) as client:
        while True:
            try:
                n = await poll_once(client)
                if n:
                    print(f"news: {n} new articles", flush=True)
                if time.time() - last_purge > 3600:
                    await db.news_purge(time.time() - 30 * 86400)   # keep 30 days
                    last_purge = time.time()
            except Exception as e:  # noqa: BLE001
                print("news collector:", type(e).__name__, e, flush=True)
            await asyncio.sleep(30)
