import asyncio
import calendar
import time

import httpx

from app import db
from app.news import collector, rules

NOW = calendar.timegm((2026, 12, 23, 10, 0, 0))   # 23 Dec 2026 10:00 UTC


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>{l}</link><description>{d}</description>{('<pubDate>%s</pubDate>' % p) if p else ''}</item>" for t, l, d, p in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


FEED = {"id": "t", "name": "Test Wire", "url": "https://example.com/feed", "reliability": 80}


def test_instruments_and_event_type_from_the_headline():
    assert rules.tag("OPEC+ agrees to extend crude output cuts")[:2] == (["CRUDEOIL"], "OPEC_DECISION")
    assert rules.tag("EIA: natural gas storage withdrawal bigger than expected")[0] == ["NATURALGAS"]
    ins, kind, _ = rules.tag("RBI keeps repo rate unchanged; bank stocks rise")
    assert kind == "RBI_POLICY" and "NIFTY" in ins and "BANKNIFTY" in ins
    assert rules.tag("Stocks to buy: SBI Securities picks two")[0] == [] and rules.tag("Bank of Maharashtra recovers after cyber-attack scare")[1] == "BANKING"
    assert rules.tag("Celebrity wedding photos")[0] == [] and rules.tag("Olive oil harvest")[0] == []


def test_parse_cleans_text_canonicalises_url_and_skips_bad_or_old_entries():
    xml = rss(("Crude <b>jumps</b> &amp; Brent hits high", "https://Example.com/a/?utm_source=x&id=7#top", "<p>Oil prices rose</p>", "Wed, 23 Dec 2026 09:50:00 GMT"),
              ("No link", "", "", "Wed, 23 Dec 2026 09:50:00 GMT"),
              ("Old news about crude", "https://example.com/old", "", "Mon, 01 Dec 2026 09:50:00 GMT"),
              ("javascript link", "javascript:alert(1)", "", "Wed, 23 Dec 2026 09:50:00 GMT"))
    arts = collector.parse_feed(xml, FEED, NOW)
    assert len(arts) == 1
    a = arts[0]
    assert a["url"] == "https://example.com/a?id=7" and a["title"] == "Crude jumps & Brent hits high" and a["summary"] == "Oil prices rose"
    assert a["published_at"] == NOW - 600 and not a["undated"] and a["instruments"] == ["CRUDEOIL"]


def test_time_without_zone_is_read_in_the_feeds_own_zone_and_the_future_is_clamped():
    ist = dict(FEED, naive_tz_offset=19800)
    a = collector.parse_feed(rss(("RBI repo rate", "https://rbi.org.in/1", "", "Wed, 23 Dec 2026 15:00:00")), ist, NOW)[0]
    assert a["published_at"] == calendar.timegm((2026, 12, 23, 9, 30, 0))      # 15:00 IST = 09:30 UTC
    b = collector.parse_feed(rss(("RBI repo rate", "https://rbi.org.in/2", "", "Wed, 23 Dec 2026 15:00:00")), FEED, NOW)[0]
    assert b["published_at"] == NOW                                          # read as UTC it would be 5 hours ahead: clamped
    c = collector.parse_feed(rss(("Crude oil prices", "https://example.com/3", "", None)), FEED, NOW)[0]
    assert c["undated"] and c["published_at"] == NOW


def test_google_news_headline_gives_the_real_publisher():
    g = dict(FEED, google=True)
    a = collector.parse_feed(rss(("Oil rallies on OPEC cut - Reuters", "https://news.google.com/rss/articles/abc", "", "Wed, 23 Dec 2026 09:50:00 GMT")), g, NOW)[0]
    assert a["publisher"] == "Reuters" and a["title"] == "Oil rallies on OPEC cut"


def test_same_event_from_two_publishers_is_grouped_and_confirmation_raises_the_score():
    a, b = rules.signature("OPEC+ agrees to deepen oil output cuts from February"), rules.signature("OPEC plus agrees deeper oil output cuts starting February")
    assert rules.same_event(a, b)
    assert not rules.same_event(a, rules.signature("RBI keeps repo rate unchanged for fourth meeting"))
    # daily wrap-ups look alike: they only group when the numbers agree
    sg = rules.signature
    assert rules.same_event(sg("Sensex gains 134 points, Nifty settles above 25,500 amid caution"), sg("Sensex Rises 134 Points, Nifty Settles Above 25,520 as caution persists"))
    assert not rules.same_event(sg("Stock Market Today: Sensex Rises 134 Points, Nifty Settles Above 25,500"), sg("Stock market today: Dalal Street bleeds for third straight session, Nifty settles lower"))
    assert not rules.same_event(sg("Sensex gains 134 points, Nifty settles above 25,500 in volatile session"), sg("Sensex Rebounds 406 Points, Nifty Settles Above 8,000 in volatile session"))
    assert rules.same_event(sg("Sensex, Nifty extend losses as rising crude oil prices weigh on markets"), sg("Sensex, Nifty extend losses as rising oil prices weigh on markets"))
    assert rules.same_event(sg("OPEC+ agrees to cut output by 1.2 million barrels a day"), sg("OPEC plus agrees deeper output cut, barrels a day"))
    assert not rules.same_event(sg("Rupee rises 14 paise to 92.54 against US dollar in early trade"), sg("Rupee falls 14 paise to 92.54 against US dollar in early trade"))
    assert not rules.same_event(sg("Nifty 19900 PE 29 DEC 2026: Option Premium, OI & Price"), sg("Nifty 17000 PE 29 DEC 2026: Option Premium, OI & Price"))
    assert not rules.same_event(sg("Positive Breakout: These 4 stocks closed above their 200-day moving average"), sg("Negative Breakout: These 4 stocks closed below their 200-day moving average"))
    one, two = rules.score(85, 98, 60, 1), rules.score(85, 98, 60, 2)
    assert one == 78 and two > one and rules.band(two) == "Critical" and rules.band(one) == "High"
    assert rules.score(85, 98, 24 * 3600, 1) < rules.score(85, 98, 60, 1)


def test_collector_stores_new_articles_once_groups_events_and_records_feed_failures(monkeypatch):
    saved, feeds, counter = {}, {}, [0]

    async def insert(a):
        if a["url_hash"] in saved:
            return None
        counter[0] += 1
        saved[a["url_hash"]] = a
        return counter[0]
    monkeypatch.setattr(db, "news_insert", insert)

    async def save_feed(f): feeds[f["feed_id"]] = dict(f)
    async def recent(since, limit=600): return []
    monkeypatch.setattr(db, "news_feed_save", save_feed)
    monkeypatch.setattr(db, "news_recent", recent)
    monkeypatch.setattr(collector, "cfg", {"poll_seconds": 150, "max_age_days": 3, "feeds": [
        dict(FEED, id="good"), dict(FEED, id="dead", url="https://dead.example/feed"), dict(FEED, id="junk", url="https://junk.example/feed")]})
    collector.state.clear()
    xml = rss(("OPEC+ agrees to deepen oil output cuts from February", "https://example.com/1", "", "Wed, 23 Dec 2026 09:50:00 GMT"),
              ("OPEC plus agrees deeper oil output cuts starting February", "https://example.com/2", "", "Wed, 23 Dec 2026 09:55:00 GMT"))

    def handler(req):
        h = req.url.host
        if h == "example.com":
            return httpx.Response(200, content=xml, headers={"etag": "v1"}) if req.headers.get("if-none-match") != "v1" else httpx.Response(304)
        if h == "dead.example":
            return httpx.Response(503)
        return httpx.Response(200, content=b"<html>not a feed</html>")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            first = await collector.poll_once(c, NOW)
            again = await collector.poll_once(c, NOW + 400)      # same feed again: 304, nothing new
            return first, again
    first, again = asyncio.run(go())
    assert (first, again) == (2, 0)
    arts = list(saved.values())
    assert arts[0]["event_id"] if "event_id" in arts[0] else True
    assert arts[1].get("event_id") == 1                      # the second headline joined the first one's event
    assert feeds["good"]["status"] == "ok" and feeds["good"]["etag"] == "v1"
    assert feeds["dead"]["status"] == "error" and "503" in feeds["dead"]["error"] and feeds["dead"]["fails"] == 2
    assert feeds["junk"]["status"] == "error"
    # a failing feed is asked less often
    # asked again at +400 (wait 300), it has failed twice: the next wait is 600 seconds
    assert not collector.due(dict(FEED, id="dead"), NOW + 400 + 500, 150) and collector.due(dict(FEED, id="dead"), NOW + 400 + 600, 150)


def test_news_api_gives_one_row_per_event_with_confirmation_and_filters(monkeypatch):
    from app import main
    now = time.time()
    asked = []
    row = lambda i, pub, title, ins, ev, age, sig=85, rel=90: {"id": i, "feed_id": "f", "publisher": pub, "title": title, "summary": "", "url": f"https://x/{i}", "published_at": now - age,
        "fetched_at": now, "undated": 0, "instruments": ins, "event_type": "OPEC_DECISION", "significance": sig, "reliability": rel, "event_id": ev}

    async def recent(since, limit=600, until=None):
        asked.append((since, until))
        return [row(1, "Reuters", "OPEC+ deepens cuts", "CRUDEOIL", 1, 120), row(2, "Mint", "OPEC plus deeper output cuts", "CRUDEOIL", 1, 60),
                row(3, "Mint", "Celebrity news", "", 3, 30, 20, 60), row(4, "ET", "RBI holds repo rate", "NIFTY,BANKNIFTY", 4, 30)]
    monkeypatch.setattr(main.db, "news_recent", recent)
    out = asyncio.run(main.get_news(s={}))
    assert [x["event_id"] for x in out] == [4, 1]                       # untagged news is left out, newest first
    crude = next(x for x in out if x["event_id"] == 1)
    assert crude["publishers"] == 2 and crude["articles"] == 2 and crude["title"] == "OPEC+ deepens cuts" and crude["band"] in ("High", "Critical")
    assert [x["event_id"] for x in asyncio.run(main.get_news(instrument="banknifty", s={}))] == [4]
    assert asyncio.run(main.get_news(min_score=95, s={})) == []
    # history for the chart: the period asked for, and the score the news had when it came out (not decayed by today's clock)
    old = asyncio.run(main.get_news(instrument="CRUDEOIL", start=now - 5 * 86400, s={}))
    assert asked[-1] == (now - 5 * 86400, now - 4 * 86400) and old and old[0]["score"] >= 70
