"""Market Terminal backend. Run from the project root:  python -m server.app"""
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import Body, FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import brief, db, extras, feeds, impact, market, options, push
from .guard import LocalGuard
from .tagger import Tagger

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf8"))
# Private values such as your email and API tokens go in config.local.json, which git ignores.
LOCAL_CFG = ROOT / "config.local.json"
if LOCAL_CFG.exists():
    CFG.update(json.loads(LOCAL_CFG.read_text(encoding="utf8")))
X_TOKEN = os.environ.get("X_BEARER_TOKEN") or CFG.get("x_bearer_token") or ""
BENCH = CFG.get("impact_benchmark", "SPY")
tagger = Tagger(CFG)


def apply_settings(s):
    """Settings saved from the UI (stored in SQLite) override config.json where they overlap."""
    if isinstance(s.get("watchlist"), list) and s["watchlist"]:
        CFG["watchlist"] = [str(x).upper() for x in s["watchlist"]][:200]
        tagger.watchlist = set(CFG["watchlist"])
    if isinstance(s.get("custom_alerts"), list):
        CFG["custom_alerts"] = [str(x).lower() for x in s["custom_alerts"]][:200]
    if isinstance(s.get("push"), dict):
        CFG["push"] = {**CFG.get("push", {}), **s["push"]}

subscribers: set[asyncio.Queue] = set()
_scan_tasks: set[asyncio.Task] = set()
status: dict[str, dict] = {}
FRESH_SECONDS = 30 * 60  # only alert on posts newer than this (feeds sometimes surface old items)
SWING_MAX_GAP = 2 * 3600  # compare hourly snapshots only; after downtime a big move isn't "within the hour"
SWING_MAX_ALERTS = 5


def broadcast(event):
    for q in list(subscribers):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


def _key(src):
    return f"{src['type']}:{src.get('handle') or src.get('query') or src.get('url')}"


async def fetch_source(src, first=False):
    t = src["type"]
    if t == "truth":
        return await feeds.fetch_truth(src, pages=src.get("backfill_pages", 5) if first else 1)
    if t == "x":
        return await feeds.fetch_x(src, X_TOKEN)
    if t == "gnews":
        return await feeds.fetch_gnews(src)
    return await feeds.fetch_rss(src)


async def poll_loop(src):
    key = _key(src)
    st = status[key] = {"person": src["person"], "type": src["type"], "ok": None, "last": None,
                        "error": None, "new": 0, "last_post": None, "warning": None}
    started = time.time()
    if src["type"] == "x" and not X_TOKEN:
        st.update(ok=False, error="disabled: no X API token (set X_BEARER_TOKEN)")
        return
    # News-coverage sources mention companies constantly; by default only direct posts raise alerts.
    can_alert = src.get("alerts", src["type"] != "gnews")
    first = True
    strikes = 0
    while True:
        delay = max(15, src.get("interval", 120))
        try:
            posts = await fetch_source(src, first)
            fresh = []
            for p in posts:
                p.update(tagger.tag(p["text"]))
                p["alert"] = p["alert"] and can_alert
                if db.insert_post(p) and not first:
                    fresh.append(p)
            for p in sorted(fresh, key=lambda x: x["ts"]):
                is_fresh = time.time() - p["ts"] < FRESH_SECONDS
                p["notify"] = p["alert"] and is_fresh
                if p["notify"]:
                    db.log_alert("post", f"{p['person']} ({p['source']})", p["text"][:500], p.get("url"), p["id"],
                                 ",".join(p["tickers"][:6]), p["ts"])
                # The browser also alerts on its custom keywords; mirror that for the phone.
                if p["notify"] or (is_fresh and push.matches_keyword(p["text"], CFG.get("custom_alerts", []))):
                    tickers = " ".join("$" + t for t in p["tickers"][:6])
                    push.fire(CFG, "post", f"{p['person']}" + (f" · {tickers}" if tickers else ""),
                              p["text"][:1000], p.get("url"))
                broadcast({"type": "post", "post": p})
            newest = max((p["ts"] for p in posts), default=0)
            st["last_post"] = max(st["last_post"] or 0, newest) or None
            st.update(ok=True, last=time.time(), error=None, new=st["new"] + len(fresh),
                      warning=feeds.silent_warning(src, st["last_post"], started))
            strikes = 0
        except Exception as e:
            error = f"{type(e).__name__}: {str(e)[:150]}"
            retry_after = feeds.rate_limited(e)
            if retry_after is not None:
                strikes += 1
                delay = feeds.backoff_delay(delay, strikes, retry_after)
                error = f"Rate limited (429), next try in {delay / 60:.0f} min"
            st.update(ok=False, last=time.time(), error=error)
        first = False
        await asyncio.sleep(delay)


async def impact_loop():
    await asyncio.sleep(20)
    while True:
        try:
            await impact.run_pending(BENCH)
        except Exception as e:
            status["impact"] = {"person": "Impact engine", "type": "internal", "ok": False,
                                "error": str(e)[:150], "last": time.time()}
        else:
            status["impact"] = {"person": "Impact engine", "type": "internal", "ok": True,
                                "error": None, "last": time.time()}
        await asyncio.sleep(60)


def on_unusual(u):
    """New unusual contract from the scanner: push it to the UI, and alert if it is big and in scope."""
    o = CFG.get("options", {})
    mentioned = {t for p in db.recent_posts(500, since=time.time() - o.get("include_mentioned_hours", 24) * 3600)
                 if p["source"] != "gnews" for t in p["tickers"]}
    u = {**u, "mentioned": u["symbol"] in mentioned}
    big = u["premium"] >= o.get("alert_premium", 500_000) and u["vol_oi"] >= o.get("alert_vol_oi", 3)
    scope = o.get("alert_scope", "mentioned")
    in_scope = scope == "all" or (scope == "watchlist" and u["symbol"] in CFG["watchlist"]) or u["mentioned"]
    if big and in_scope:
        title = f"Unusual options: {u['symbol']} {u['exp'][5:]} {u['strike']:g}{u['type']}"
        body = (f"${u['premium']:,.0f} premium · {u['volume']:,} contracts ({u['vol_oi']}x OI) · {u['fill']}"
                + (f" · leans {u['lean']}" if u["lean"] else "") + (" · mentioned in a post" if u["mentioned"] else ""))
        url = f"https://finance.yahoo.com/quote/{u['contract']}/"
        db.log_alert("flow", title, body, url, u["contract"], u["symbol"])
        push.fire(CFG, "flow", title, body, url)
    broadcast({"type": "flow", "item": u, "notify": big and in_scope})


async def options_loop():
    if not CFG.get("options", {}).get("enabled", True):
        return
    await asyncio.sleep(10)
    while True:
        try:
            await options.scan(CFG, on_unusual)
            status["options"] = {"person": "Options scanner", "type": "internal", "ok": True, "last": time.time(),
                                 "error": f"{len(options.state['errors'])} tickers failed" if options.state["errors"] else None,
                                 "new": len(options.state["by_symbol"])}
        except Exception as e:
            status["options"] = {"person": "Options scanner", "type": "internal", "ok": False,
                                 "error": str(e)[:150], "last": time.time()}
        # CBOE data is ~15 min delayed and frozen outside market hours, so scan slowly when closed.
        await asyncio.sleep(CFG["options"].get("scan_minutes", 10) * 60 if options.market_open_now() else 3600)


async def brief_loop():
    await asyncio.sleep(30)
    while True:
        try:
            if brief.due(CFG, db.get_brief()):
                b = await brief.build(CFG)
                db.save_brief(b["day"], b)
                db.log_alert("brief", b["kind"], b["headline"], None, b["day"])
                push.fire(CFG, "brief", f"Market Terminal: {b['kind']} brief", b["headline"])
                broadcast({"type": "brief", "day": b["day"], "kind": b["kind"], "headline": b["headline"]})
        except Exception as e:
            status["brief"] = {"person": "Brief scheduler", "type": "internal", "ok": False, "error": str(e)[:150], "last": time.time()}
        await asyncio.sleep(30)


async def archive_loop():
    """Keep a permanent history of the side-panel data that the free sources only show briefly."""
    await asyncio.sleep(45)
    n = 0
    while True:
        try:
            items = await market._cached(("news",), 120, lambda: feeds.fetch_news(CFG["news_feeds"]))
            for it in items:
                it["tickers"] = tagger.tag(it["title"])["tickers"]
            db.archive_news(items)
            for sym in CFG["watchlist"][:25]:
                if options.optionable(sym):
                    try:
                        tn = await market._cached(("tn", sym), 900, lambda s=sym: feeds.ticker_news(s))
                        db.archive_news([{**t, "tickers": [sym]} for t in tn])
                    except Exception:
                        pass
            if n % 3 == 0:
                db.archive_congress(await extras.congress())
                for mode in ("latest", "buys", "big", "cluster"):
                    db.archive_insiders(await extras.insiders(mode))
            if n % 6 == 0:
                rows = []
                for tag in CFG.get("brief", {}).get("poly_tags", ["economy"]):
                    for e in await extras.polymarket(tag):
                        rows += [{"venue": "Polymarket", "event": e["title"], "label": m["label"], "yes": m["yes"]} for m in e["markets"]]
                for e in await extras.kalshi():
                    rows += [{"venue": "Kalshi", "event": e["title"], "label": m["label"], "yes": m["yes"]} for m in e["markets"]]
                last_ts, last_rows = db.last_prediction_snapshot()
                db.snapshot_predictions(rows)
                if last_ts and time.time() - last_ts < SWING_MAX_GAP:
                    alert_prediction_swings(last_rows, rows)
            status["archive"] = {"person": "Database archiver", "type": "internal", "ok": True, "last": time.time(), "error": None}
        except Exception as e:
            status["archive"] = {"person": "Database archiver", "type": "internal", "ok": False, "last": time.time(),
                                 "error": f"{type(e).__name__}: {str(e)[:150]}"}
        n += 1
        await asyncio.sleep(600)


def alert_prediction_swings(before, after):
    """Log and push the biggest moves between two hourly snapshots."""
    points = CFG.get("prediction_alert_points", 10)
    if not points:
        return
    for s in extras.prediction_swings(before, after, points)[:SWING_MAX_ALERTS]:
        title = f"{s['venue']}: {s['event']}"
        body = f"{s['label']}: {s['was'] * 100:.0f}% to {s['yes'] * 100:.0f}% within the hour"
        db.log_alert("prediction", title, body)
        push.fire(CFG, "prediction", title, body)
        broadcast({"type": "prediction", "title": title, "body": body})


@asynccontextmanager
async def lifespan(app):
    db.conn()
    apply_settings(db.get_settings())
    tasks = [asyncio.create_task(poll_loop(s)) for s in CFG["sources"] if s.get("enabled", True)]
    tasks.append(asyncio.create_task(impact_loop()))
    tasks.append(asyncio.create_task(options_loop()))
    tasks.append(asyncio.create_task(brief_loop()))
    tasks.append(asyncio.create_task(archive_loop()))
    yield
    for t in tasks:
        t.cancel()
    await market.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(LocalGuard)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def safe(fn):
    """Wrap a data call so a broken upstream source returns an error JSON instead of a 500."""
    async def run(*a, **kw):
        try:
            return await fn(*a, **kw)
        except Exception as e:
            return JSONResponse({"error": f"{type(e).__name__}: {str(e)[:200]}"}, status_code=502)
    return run


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/config")
async def config():
    return {
        "watchlist": CFG["watchlist"], "tape": CFG["tape"], "benchmark": BENCH,
        "options_universe": CFG.get("options", {}).get("universe", []),
        "people": sorted({s["person"] for s in CFG["sources"] if s.get("enabled", True)} | set(db.persons())),
        "alert_keywords": CFG.get("alert_keywords", []),
        "categories": [r["name"] for r in CFG.get("rules", [])],
        "x_enabled": bool(X_TOKEN),
        "brief_time": CFG.get("brief", {}).get("time_et", "08:30"),
    }


@app.get("/api/posts")
async def posts(limit: int = 200, person: str | None = None, ticker: str | None = None,
                alerts: bool = False, since: int | None = None, q: str | None = None):
    return db.recent_posts(min(limit, 1000), person, ticker, since, alerts, q)


@app.get("/api/post/{pid:path}")
async def post(pid: str):
    p = db.get_post(pid)
    if p and not p["impact"]:
        try:
            p["impact"], _ = await impact.compute(p, BENCH)
        except Exception:
            pass
    return p or JSONResponse({"error": "not found"}, status_code=404)


@app.get("/api/quotes")
async def quotes(symbols: str):
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:60]
    return await market.quotes(syms)


@app.get("/api/chart")
async def chart(symbol: str, range: str = "5d"):
    return await safe(market.candles)(symbol.upper(), range)


@app.get("/api/news")
async def news(symbol: str | None = None):
    async def get():
        if symbol:
            return await market._cached(("tn", symbol), 180, lambda: feeds.ticker_news(symbol.upper()))
        items = await market._cached(("news",), 120, lambda: feeds.fetch_news(CFG["news_feeds"]))
        for it in items:
            it.update({k: v for k, v in tagger.tag(it["title"]).items() if k in ("tickers", "alert")})
        return items
    return await safe(get)()


@app.get("/api/calendar")
async def calendar():
    return await safe(extras.calendar)()


@app.get("/api/congress")
async def congress(ticker: str | None = None, member: str | None = None, archive: bool = False):
    if archive:
        return db.search_congress(ticker, member)
    return await safe(extras.congress)(ticker, member)


@app.get("/api/insiders")
async def insiders(mode: str = "latest", ticker: str | None = None):
    if mode == "archive":
        return db.search_insiders(ticker.upper() if ticker else None)
    return await safe(extras.insiders)(mode, ticker.upper() if ticker else None)


@app.get("/api/13f")
async def filings_13f():
    return await safe(extras.filings_13f)(CFG["sec_user_agent"])


@app.get("/api/predictions")
async def predictions(venue: str = "poly", tag: str = "economy"):
    if venue == "kalshi":
        return await safe(extras.kalshi)()
    return await safe(extras.polymarket)(tag)


@app.get("/api/options/flow")
async def options_flow(symbol: str | None = None):
    data = options.flow(symbol.upper() if symbol else None)
    o = CFG.get("options", {})
    mentioned = {t for p in db.recent_posts(500, since=time.time() - o.get("include_mentioned_hours", 24) * 3600)
                 if p["source"] != "gnews" for t in p["tickers"]}
    for u in data["unusual"]:
        u["mentioned"] = u["symbol"] in mentioned
    for r in data["summary"]:
        r["mentioned"] = r["symbol"] in mentioned
    data["universe_size"] = len(options.universe(CFG))
    return data


@app.post("/api/options/scan")
async def options_scan():
    if not options.state["scanning"]:
        t = asyncio.create_task(options.scan(CFG, on_unusual))
        _scan_tasks.add(t)  # keep a reference so the task isn't garbage collected mid-scan
        t.add_done_callback(_scan_tasks.discard)
    return {"ok": True}


@app.get("/api/brief")
async def get_brief(day: str | None = None, refresh: bool = False):
    async def run():
        if refresh:
            b = await brief.build(CFG)
            db.save_brief(b["day"], b)
            return b
        return db.get_brief(day) or {"empty": True}
    return await safe(run)()


@app.get("/api/brief/days")
async def brief_days():
    return db.brief_days()


@app.get("/api/settings")
async def get_settings():
    saved = db.get_settings()
    return {"watchlist": CFG["watchlist"], **saved, "_saved": list(saved)}


@app.put("/api/settings")
async def put_settings(values: dict = Body(...)):
    allowed = {k: v for k, v in values.items()
               if k in ("watchlist", "custom_alerts", "ui", "history", "mkmode", "tab", "sym", "push")}
    db.put_settings(allowed)
    apply_settings(allowed)
    return {"ok": True}


@app.post("/api/push/test")
async def push_test():
    if not push.settings(CFG)["topic"]:
        return JSONResponse({"error": "Set an ntfy topic first"}, status_code=400)
    ok = await push.send(CFG, "post", "Market Terminal", "Test alert: phone notifications work.", force=True)
    if not ok:
        return JSONResponse({"error": push.last_error or "ntfy didn't accept the message"}, status_code=502)
    return {"ok": True}


@app.get("/api/profiles")
async def profiles(symbols: str):
    """Sector/industry/type for watchlist sorting; cached in SQLite for 30 days."""
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:200]
    have = db.get_profiles(syms)
    sem = asyncio.Semaphore(4)

    async def one(s):
        async with sem:
            try:
                p = await market.profile(s)
            except Exception:
                return
        db.save_profile(p)
        have[s] = p
    await asyncio.gather(*(one(s) for s in syms if s not in have))
    return have


@app.get("/api/search")
async def search(q: str):
    return await safe(market.search)(q)


@app.get("/api/alerts")
async def alerts(limit: int = 300, kind: str | None = None):
    return db.alert_log(min(limit, 2000), kind)


@app.get("/api/news/archive")
async def news_archive(q: str | None = None, ticker: str | None = None, limit: int = 300):
    return db.search_news(q, ticker, min(limit, 2000))


@app.get("/api/db/stats")
async def db_stats():
    return db.stats()


@app.get("/api/trackrecord")
async def trackrecord():
    return impact.track_record(BENCH)


@app.get("/api/trackrecord.csv")
async def trackrecord_csv():
    return Response(impact.track_record_csv(BENCH), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="track-record.csv"'})


@app.get("/api/status")
async def get_status():
    return status


@app.get("/api/stream")
async def stream():
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    subscribers.add(q)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT") or CFG.get("port", 8765))
    print(f"\n  MARKET TERMINAL  ->  http://127.0.0.1:{port}\n")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
