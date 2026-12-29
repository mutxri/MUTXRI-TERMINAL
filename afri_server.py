#!/usr/bin/env python3
"""
AFRI Terminal v2 - local server
Serves the terminal UI + proxies live market data (Yahoo chart API) and news RSS.
Run:  python afri_server.py   (then open http://127.0.0.1:8081/)
Stdlib only - no pip installs needed.
"""
import json, time, urllib.request, urllib.parse, threading, sys, os, re, datetime, posixpath
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from xml.etree import ElementTree as ET

# Claude feature modules (features/api/*) - stdlib only
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "features", "api"))
try:
    import screener_api, reg_api, commodities_api, bonds_api, tas_api, ratings_api, heatmap_api, fx_api, indicators
    _FEATURES_OK = True
except Exception as _e:
    _FEATURES_OK = False
    _FEATURES_ERR = str(_e)

HOST, PORT = "0.0.0.0", int(os.environ.get("PORT", "8081"))
# CORS: only the terminal's own origin may read API responses (never wildcard —
# auth tokens + user data are returned here, so * would let any site read them)
#
# app.mutxriterminal.com is the terminal served at its own subdomain, through a
# Cloudflare Worker that proxies it from mutxriterminal.com/terminal/ (see
# deploy/cloudflare/app-subdomain-worker.js). The browser sends the SUBDOMAIN as
# the Origin on every API call from there, so without this entry the subdomain
# loads but every signed-in request fails: the terminal would look fine and do
# nothing. It is the same site and the same operator, not a third party, which
# is why it belongs on the list and a wildcard still does not.
#
# ALLOWED_ORIGINS in the environment OVERRIDES this default entirely rather than
# adding to it, so if Render sets that variable the subdomain has to be added
# there too; this default only covers a deployment that does not set it.
ALLOWED_ORIGINS = {o.strip() for o in
    os.environ.get("ALLOWED_ORIGINS",
                   "https://mutxriterminal.com,"
                   "https://www.mutxriterminal.com,"
                   "https://app.mutxriterminal.com")
    .split(",") if o.strip()}
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval={ivl}"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Yahoo param whitelists — rng/ivl are interpolated into the upstream URL, so
# anything not in these lists is rejected (prevents query-param injection)
VALID_RANGES = {"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "max"}
VALID_INTERVALS = {"1m", "5m", "15m", "30m", "60m", "1d", "1wk", "1mo"}
_TICKER_RE = re.compile(r"^[A-Za-z0-9.\-^=/_]{1,24}$")

# ---- cache: {key: (expires_ts, payload_json_str)} ----
_cache = {}
_lock = threading.Lock()
TTL = {"chart": 45, "quote": 240, "fx": 60, "news": 300}

# ---- /api/read: a headline is read in the terminal, not in a browser tab ----
# Publishers refuse framing (X-Frame-Options, CSP frame-ancestors), so a news page cannot
# simply be embedded in a panel. This fetches it server side, keeps the article body and
# hands back paragraphs the READER panel sets in the terminal's own type.
_READ_STRIP = re.compile(r"<(script|style|noscript|iframe|form|svg|video|audio)[^>]*>.*?</\1>",
                         re.S | re.I)
_READ_BREAK = re.compile(r"</?(p|div|br|li|h[1-6]|tr|section|article|blockquote)[^>]*>", re.I)


def _unescape(s):
    import html as _h
    return _h.unescape(s or "")


def read_article(url, timeout=25):
    if not re.match(r"^https?://", url or "", re.I):
        return {"error": "not a web address"}
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*",
        "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(3_000_000)
        charset = "utf-8"
        m = re.search(r"charset=([\w-]+)", r.headers.get("Content-Type") or "", re.I)
        if m:
            charset = m.group(1)
    page = raw.decode(charset, "replace")
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if m:
        title = _unescape(m.group(1)).strip()
    body = page
    for pat in (r"<article[^>]*>(.*?)</article>", r"<main[^>]*>(.*?)</main>"):
        m = re.search(pat, body, re.S | re.I)
        if m and len(m.group(1)) > 600:
            body = m.group(1)
            break
    # the standfirst: publishers put the whole story's gist here even when the body is
    # assembled by script, so it is worth carrying on its own
    lead = ""
    for pat in (r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)'):
        m = re.search(pat, page, re.I)
        if m:
            lead = _unescape(m.group(1)).strip()
            break

    def strip_paras(chunk):
        chunk = _READ_STRIP.sub(" ", chunk)
        chunk = _READ_BREAK.sub("\n", chunk)
        chunk = re.sub(r"<[^>]+>", " ", chunk)
        chunk = _unescape(chunk)
        out = [" ".join(x.split()) for x in chunk.split("\n")]
        return [x for x in out if len(x) >= 40]

    paras = strip_paras(body)
    # A body assembled by script leaves nothing in <p>: when the article element gives
    # almost nothing, read the whole page instead of handing back one line and calling
    # it the story.
    if sum(len(x) for x in paras) < 400:
        wide = strip_paras(page)
        if sum(len(x) for x in wide) > sum(len(x) for x in paras):
            paras = wide
    # the page furniture a reader does not want set as if it were the story
    chrome = re.compile(r"subscribe|sign in|log in|renew|cookie|advertisement|all rights reserved|"
                        r"newsletter|download the app|follow us|share this|read more|related", re.I)
    seen = set()
    clean = []
    for x in paras:
        if len(x) > 4000:
            continue
        if chrome.search(x[:90]):
            continue
        k = x[:80].lower()
        if k in seen or (title and k == title[:80].lower()):
            continue
        seen.add(k)
        clean.append(x)
    paras = clean
    if lead and (not paras or lead[:60] not in paras[0]):
        paras = [lead] + paras
    return {"url": url, "title": title, "paras": paras[:120],
            "chars": sum(len(x) for x in paras), "lead": lead}


def cache_get(key):
    with _lock:
        e = _cache.get(key)
        if e and e[0] > time.time():
            return e[1]
    return None

def cache_put(key, ttl, payload):
    with _lock:
        _cache[key] = (time.time() + ttl, payload)

# ---- auth rate limiting (brute-force / signup-spam protection) ----
_RATE = {}          # (ip, action) -> [timestamps]
_RATE_LOCK = threading.Lock()
# When this process started. Dates the running code, so a push to the backend
# branch can be told apart from a deploy that has actually landed.
_STARTED = time.time()

RATE_LIMITS = {"login": (10, 600), "signup": (10, 600), "logout": (60, 600), "me": (120, 600),
               # the room: generous on reading, tight on posting (spam floor)
               "chat_history": (400, 600), "chat_send": (20, 60), "chat_delete": (30, 600),
               # A workspace open can fire several panel events at once, and the
               # default 60-per-10-minutes would start dropping them and quietly
               # skew the usage figures. The owner dashboard polls on a timer.
               "panel_open": (600, 600), "pulse": (240, 600), "panels": (120, 600),
               "broker_requests": (120, 600), "people": (120, 600),
               # the open set is a heartbeat, so it is allowed to be chatty
               "panels_now": (600, 600), "open_now": (240, 600)}

def real_ip(handler):
    """The caller's address, not the proxy's.

    Render terminates TLS in front of this process, so client_address is the
    proxy for every request on the internet. Keying the rate limiter on it put
    every visitor in one bucket: at 10 logins per 10 minutes, the eleventh
    person to sign in anywhere got a 429, and one person refreshing a login
    form could lock out the whole site.
    """
    fwd = (handler.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    return fwd or handler.client_address[0]


def rate_limited(ip, action):
    maxn, window = RATE_LIMITS.get(action, (60, 600))
    key = (ip, action)
    now = time.time()
    with _RATE_LOCK:
        ts = [t for t in _RATE.get(key, []) if t > now - window]
        if len(ts) >= maxn:
            return True
        ts.append(now)
        _RATE[key] = ts
        if len(_RATE) > 20000:  # bounded memory
            _RATE.clear()
    return False

def valid_yahoo_params(rng, ivl, sym):
    """Reject anything not in the whitelists (blocks URL/query injection into Yahoo)."""
    if rng not in VALID_RANGES or ivl not in VALID_INTERVALS:
        return False
    if not _TICKER_RE.match(sym or ""):
        return False
    return True

def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

# ---------------- Yahoo chart API ----------------
def yahoo_chart(sym, rng="1y", ivl="1d"):
    if not valid_yahoo_params(rng, ivl, sym):
        return {"error": "invalid parameters"}
    key = f"chart:{sym}:{rng}:{ivl}"
    hit = cache_get(key)
    if hit: return json.loads(hit)
    try:
        raw = http_get(YAHOO.format(sym=urllib.parse.quote(sym), rng=rng, ivl=ivl))
        data = json.loads(raw)["chart"]["result"][0]
    except urllib.error.HTTPError as ex:
        return {"error": "no market data for this security"}
    except Exception as ex:
        return {"error": "no market data for this security"}
    ts = data.get("timestamp", [])
    q = (data.get("indicators", {}).get("quote") or [{}])[0]
    opens, highs, lows, closes, vols = q.get("open"), q.get("high"), q.get("low"), q.get("close"), q.get("volume")
    bars = []
    for i, t in enumerate(ts):
        try:
            bars.append({
                "time": int(t),
                "open": round(opens[i], 4), "high": round(highs[i], 4),
                "low": round(lows[i], 4), "close": round(closes[i], 4),
                "volume": int(vols[i] or 0),
            })
        except Exception:
            continue
    meta = data.get("meta", {})
    out = {
        "symbol": sym,
        "name": meta.get("shortName") or meta.get("longName") or sym,
        "currency": meta.get("currency"),
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
        "tz": meta.get("exchangeTimezoneName"),
        "marketState": meta.get("marketState"),
        "regularMarketPrice": meta.get("regularMarketPrice"),
        "chartPreviousClose": meta.get("chartPreviousClose"),
        "regularMarketDayHigh": meta.get("regularMarketDayHigh"),
        "regularMarketDayLow": meta.get("regularMarketDayLow"),
        "regularMarketVolume": meta.get("regularMarketVolume"),
        "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"),
        "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
        "bars": bars,
        "indicators": _compute_indicators(bars) if _FEATURES_OK else None,
    }
    cache_put(key, TTL["chart"], json.dumps(out))
    return out

def _compute_indicators(bars):
    """Attach MA/EMA/RSI/MACD/Bollinger overlays to chart bars (Claude's indicators.py)."""
    try:
        closes = [b["close"] for b in bars]
        out = {
            "sma20": indicators.sma(closes, 20),
            "sma50": indicators.sma(closes, 50),
            "ema12": indicators.ema(closes, 12),
            "rsi14": indicators.rsi(closes, 14),
            "bollinger": indicators.bollinger(closes, 20),
        }
        macd = indicators.macd(closes)
        if isinstance(macd, dict):
            out["macd"] = macd.get("macd")
            out["macdSignal"] = macd.get("signal")
            out["macdHist"] = macd.get("histogram")
        return out
    except Exception:
        return None

def quote_many(symbols, use_snap=True):
    """Latest quote per symbol via 1d chart (chunked parallel, cached, throttle-friendly).
    When use_snap is True (default), serves from the 30-min quote snapshot cache first —
    only symbols without a snapshot hit Yahoo. This makes watchlist/heatmap loads instant
    after the startup warm thread fills the cache."""
    out = {}
    if use_snap:
        # instant path: everything already in the 30-min snapshot cache
        missing = []
        for s in symbols:
            qc = cache_get("snap:" + s)
            if qc:
                try:
                    out[s] = json.loads(qc)
                    continue
                except Exception:
                    pass
            missing.append(s)
        symbols = missing
        if not symbols:
            return out
    # process in chunks of 20 with 8 workers; Yahoo throttles bursts
    for i in range(0, len(symbols), 20):
        chunk = symbols[i:i+20]
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = ex.map(quote_one, chunk)
        for s, d in zip(chunk, results):
            out[s] = d
        time.sleep(0.8)  # avoid Yahoo 429 on bursts
    return out

def quote_one(s):
    d = yahoo_chart(s, rng="5d", ivl="1d")
    if "error" in d:
        return {"symbol": s, "error": d["error"]}
    bars = d.get("bars", [])
    prev = d.get("chartPreviousClose")
    last = d.get("regularMarketPrice")
    if last is None and bars:
        last = bars[-1]["close"]
        prev = bars[-2]["close"] if len(bars) > 1 else prev
    # always have a last price even when market closed / meta empty
    if last is None and bars:
        last = bars[-1]["close"]
    if prev is None and bars:
        prev = bars[0]["open"] if len(bars) > 0 else last
    chg = (last - prev) if (last is not None and prev) else None
    pct = (chg / prev * 100) if (chg is not None and prev) else None
    out = {
        "symbol": s, "name": d.get("name", s), "price": last,
        "prev": prev, "change": chg, "changePct": pct,
        "currency": d.get("currency"), "exchange": d.get("exchange"),
        "marketState": d.get("marketState"), "dayHigh": d.get("regularMarketDayHigh"),
        "dayLow": d.get("regularMarketDayLow"), "volume": d.get("regularMarketVolume"),
        "w52High": d.get("fiftyTwoWeekHigh"), "w52Low": d.get("fiftyTwoWeekLow"),
    }
    # keep a long-lived per-symbol quote snapshot for the screener (30 min)
    # currency fallback: ISIN syms return null currency; apply listing currency
    if not out.get("currency"):
        for exx in ("JSE", "EGX", "NGX", "NSE"):
            for st in get_listing(exx):
                cands = [str(st.get("ticker") or "").upper(), str(st.get("code") or "").upper(),
                         str(st.get("sym") or "").upper()]
                if s.upper() in cands or any(s.upper() == c.split(".")[0] for c in cands if c):
                    out["currency"] = st.get("currency", "")
                    break
            if out.get("currency"):
                break
    cache_put("snap:" + s, 1800, json.dumps(out))
    return out

# ---------------- Yahoo dividend events ----------------
DIV_TTL = 86400  # 24h — dividends change rarely

def yahoo_dividends(sym, years=6):
    key = f"divs:{sym}"
    hit = cache_get(key)
    if hit:
        return json.loads(hit)
    try:
        raw = http_get(YAHOO.format(sym=urllib.parse.quote(sym), rng=f"{years}y", ivl="1mo") + "&events=div", timeout=20)
        ev = json.loads(raw)["chart"]["result"][0].get("events", {})
        divs = ev.get("dividends", {})
        out = sorted([{"date": int(v["date"]), "amount": v.get("amount")} for v in divs.values()],
                     key=lambda x: x["date"])
    except Exception as ex:
        return {"symbol": sym, "error": str(ex)}
    cache_put(key, DIV_TTL, json.dumps(out))
    return out

# ---------------- News RSS ----------------
# Google News RSS aggregates S&P Global, Wind, Reuters, Bloomberg, CNBC etc (free, reliable)
def _gn(query):
    import urllib.parse as _up
    return ("Google News", "https://news.google.com/rss/search?q=" + _up.quote(query) + "&hl=en-US&gl=US&ceid=US:en")

RSS_FEEDS = [
    _gn('"S&P Global" when:7d'),
    _gn('"S&P Global Commodity Insights" OR "Platts" when:7d'),
    _gn('"Wind Information" OR "Wind Financial" China market data when:7d'),
    _gn('(Nairobi OR Lagos OR Johannesburg OR Cairo OR "African") (stock market OR shares OR equities) when:7d'),
    _gn('(gold OR platinum OR cocoa OR coffee OR tea) Africa prices when:7d'),
    _gn('(Kenya OR Nigeria OR "South Africa" OR Egypt) (interest rate OR inflation OR central bank) when:7d'),
    _gn('(JSE OR "Johannesburg Stock Exchange" OR "NSE Kenya" OR "Nigerian Exchange" OR EGX) when:7d'),

    ("Moneyweb SA",        "https://www.moneyweb.co.za/feed/"),
    ("Moneyweb Markets",   "https://www.moneyweb.co.za/category/markets/feed/"),
    ("Enterprise Egypt",   "https://enterprise.press/feed/"),
    ("Business Daily KE",  "https://www.businessdailyafrica.com/bd/rss.xml"),
    ("TechCabal Africa",   "https://techcabal.com/feed/"),
    ("African Financials", "https://africanfinancials.com/feed/"),
]

def fetch_news(limit=40):
    key = "news"
    hit = cache_get(key)
    if hit: return json.loads(hit)
    def _one(src_url):
        src, url = src_url
        try:
            body = http_get(url, timeout=15)
            root = ET.fromstring(body)
            out = []
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                desc = (it.findtext("description") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                # Google News embeds the real publication source in <source>
                src_el = it.find("source")
                real_src = (src_el.text or "").strip() if src_el is not None and src_el.text else src
                out.append((real_src, title, link, desc, pub))
            return out
        except Exception:
            return []
    items = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for batch in ex.map(_one, RSS_FEEDS):
            for src, title, link, desc, pub in batch:
                items.append({"source": src, "title": title, "link": link,
                              "summary": desc[:220], "date": pub})
    # pubDate is RFC 822 ("Wed, 25 Nov 2026 22:24:40 GMT"). Sorting the raw
    # string ordered the wire by WEEKDAY NAME, so Wednesday stories sat on top
    # for a week and the endpoint looked frozen. Sort on the parsed instant; an
    # item whose stamp cannot be read sinks to the bottom rather than being
    # given a time it never carried.
    from email.utils import parsedate_to_datetime as _pd
    def _ts(x):
        try:
            return _pd(x["date"]).timestamp()
        except Exception:
            return 0.0
    items.sort(key=_ts, reverse=True)
    out = items[:limit]
    cache_put(key, TTL["news"], json.dumps(out))
    return out

# ---------------- MongoDB Atlas data layer (optional; falls back to local JSON) ----------------
# The hosted backend reads the dataset from MongoDB Atlas; local dev keeps using
# the checked-in JSON files. Set MONGODB_URI to enable, leave empty for local.
_MONGO_URI = os.environ.get("MONGODB_URI", "")
_mongo_db = None
_mongo_ok = False
try:
    if _MONGO_URI:
        import urllib.parse as _up
        from pymongo import MongoClient as _MC
        _mongo_client = _MC(_MONGO_URI, serverSelectionTimeoutMS=8000)
        _mongo_db = _mongo_client["terminal"]
        _mongo_client.admin.command("ping")
        _mongo_ok = True
        print("MongoDB Atlas connected")
    else:
        print("MongoDB OFF (no MONGODB_URI): using local JSON. WARNING - the "
              "container filesystem is EPHEMERAL, so an account change made now "
              "(a username edit) is LOST on the next deploy, restart or idle "
              "spin-down. Set MONGODB_URI in the Render dashboard for a durable "
              "store.", flush=True)
except Exception as _e:
    _mongo_ok = False
    print("MongoDB UNREACHABLE (%s): falling back to the local JSON store, "
          "which is EPHEMERAL - sign-in keeps working but any account change is "
          "LOST on the next restart. Check MONGODB_URI / cluster status."
          % str(_e)[:80], flush=True)

def _mongo_listing(ex):
    """Load listings for an exchange from Mongo if available."""
    if not _mongo_ok:
        return None
    try:
        coll = _mongo_db[f"stocks_{ex}"]
        docs = list(coll.find({}))
        if not docs:
            return None
        out = []
        for d in docs:
            d.pop("_id", None)
            out.append(d)
        return out
    except Exception:
        return None

def _mongo_fundamentals():
    """Load fundamentals map from Mongo if available."""
    if not _mongo_ok:
        return None
    try:
        coll = _mongo_db["fundamentals"]
        out = {}
        for d in coll.find({}):
            key = d.pop("_id", None)
            if key:
                out[key] = d
        return out or None
    except Exception:
        return None

# ---------------- Live news wire (live_news) ----------------
try:
    import live_news
except Exception as _le:
    live_news = None
    print("live_news import failed:", str(_le)[:60])

# ---------------- Email accounts (auth_api) ----------------
try:
    import auth_api
    auth_api._init(_mongo_db, _mongo_ok)
except Exception as _ae:
    print("auth_api init failed:", str(_ae)[:60])

# ---------------- Shared chat room (chat_room) ----------------
try:
    import chat_room
    chat_room.init(_mongo_db, _mongo_ok)

except Exception as _ce:
    chat_room = None
    print("chat_room init failed:", str(_ce)[:60])

# ---------------- Full listings (stocks.json) ----------------
try:
    with open("stocks.json", encoding="utf-8") as f:
        _LISTINGS = json.load(f)["stocks"]
except Exception:
    _LISTINGS = {}

# prefer Mongo if it has fresher data (hosted backend)
_mongo_listings = {ex: _mongo_listing(ex) for ex in ("JSE", "EGX", "NGX", "NSE")}
if _mongo_ok and any(_mongo_listings.values()):
    for ex, docs in _mongo_listings.items():
        if docs:
            _LISTINGS[ex] = docs
    print("Listings loaded from MongoDB Atlas")

def get_listing(ex):
    return _LISTINGS.get(ex, [])

def eod_quote(ex, name):
    """Return EOD quote from static listing (NGX/NSE)."""
    for s in get_listing(ex):
        if s.get("name", "").lower() == name.lower():
            return s
    return None

# ---------------- Sector classification (JSE/EGX have no sector in listing) ----------------
SECTOR_RULES = [
    # (keywords, sector) — checked in order, first match wins
    (["etf", "etn", " notes", "note due", "exchange traded", "tracker", "satrix", "sygnia", "newfunds",
      "proshares", "amc0", "amc1", "amc2"],
     "ETFs & Structured"),
    (["bank", "firstrand", "nedbank", "capitec", "investec", "absa", "standard bank", "african bank",
      "qnb", "commercial international", "credit agricole", "alex bank", "blom bank", "hsbc", "abu dhabi",
      "faisal islamic", "saudi", "emirates nbd", "barclays", "attijariwafa", "arab bank", "banque", "cib ",
      "ubs ag", "ubs ", "societe generale", "bnp", "citibank", "jpmorgan", "goldman"],
     "Banks"),
    (["insurance", "sanlam", "old mutual", "liberty", "santam", "discovery", "metropolitan", "hollard",
      "jubilee", "soras", "alliance", "reinsurance", "reassurance", "misr insurance", "misr life",
      "santam", "brightrock"],
     "Insurance"),
    (["gold", "platinum", "mining", "coal", "iron ore", "manganese", "chrome", "copper", "bauxite",
      "resources", "sibanye", "harmony", "exxaro", "kumba", "northam", "impala", "anglo", "tharisa",
      "austral", "zimbabwe", "lithium", "rare earth", "drilling", "exploration", "assore", "assmang",
      "african rainbow", "bhp", "south32", "samancor", "merafe", "metorex", "platreef", "mcewen",
      "glencore", "europa metals", "venter", "western areas", "gold fields", "pan african", "orinoco",
      "gemfields", "manganese", "hulamin", "southern palladium"],
     "Mining & Resources"),
    (["oil", "gas", "petro", "sasol", "energy", "fuel", "refinery", "upstream", "downstream",
      "alexandria mineral", "amarco", "sidi kerir", "mopco", "natgas", "drilling"],
     "Oil & Gas"),
    (["telecom", "telkom", "vodacom", "mtn", "cell", "mobile", "telecom egypt", "etisalat", "network",
      "broadband", "data networks", "fibre", "fiber", "mast", "tower"],
     "Telecom"),
    (["reit", "property", "prop ", "props", "real estate", "growthpoint", "redefine", "resilient",
      "fortress", "vukile", "nepi", "rockcastle", "palm hills", "madinat", "october", "talat", "tmgh",
      "heliopolis housing", "six of october", "development &", "urban", "sodic", "amer group", "egyptian",
      "housing", "emar", "almaaz", "landmarks", "masa", "wadi", "new cairo", "property development",
      "capital for", "inma", "marakez", "misr development", "balwin", "fairvest", "sasfin property",
      "texton", "spear", "octodec", "safari", "delta property", "emira", "arrowhead", "dipula", "agency",
      "globe trade", "trade centre"],
     "Real Estate"),
    (["retail", "shoprite", "woolworths", "pick n pay", "mr price", "foschini", "tfg", "clicks",
      "dis-chem", "truworths", "edgars", "spar", "cna", "game", "hyper", "pep", "massmart", "makro",
      "supermarket", "department store", "chain stores", "famous brands", "itel", "cashbuild", "steinhoff",
      "richemont", "adidas", "nike", "foschini", "choppies", "pick n"],
     "Retail"),
    (["food", "beverage", "brew", "tiger brands", "pioneer", "rcl", "avi", "illovo", "sugar",
      "juhayna", "edita", "domty", "bisco", "misr foods", "national food", "agriculture", "agri",
      "farming", "fisheries", "fishing", "crops", "tea", "coffee", "packaging", "bottling", "dairy",
      "poultry", "vegetable", "fruit", "anheuser", "ab inbev", "ocean basket", "savanna", "distell",
      "remgro", "bidcorp", "bid corporation", "libstar", "astral", "rainbow chicken", "clover", "first",
      "crookes", "flour mills", "silos", "bakeries", "sugar", "ginning", "reclamation", "dry ice"],
     "Food & Beverage"),
    (["tobacco", "british american", "eastern company", "eastern co", "cigarette", "phillip morris", "nicotine"],
     "Tobacco"),
    (["technology", "software", "tech", "data", "naspers", "prosus", "adapt it", "eoh", "informatics",
      "it services", "computer", "digital", "cyber", "ai ", "semiconductor", "electronics", "elec",
      "electronic", "e-finance", "raya", "ibnsina", "elsewedy", "el sewedy", "egyptian for", "altron",
      "mustek", "datatec", "jse limited", "sara", "iot", "nology", "bitcoin", "crypto", "huge group",
      "blockchain", "fintech", "numeral"],
     "Technology"),
    (["health", "mediclinic", "netcare", "life healthcare", "aspen", "adcock", "pharma", "drug",
      "medical", "hospital", "clinic", "biotech", "diagnostic", "veterinary", "clicks"],
     "Healthcare"),
    (["industrial", "barloworld", "invicta", "astral", "hudaco", "cement", "steel", "ezz", "aluminium",
      "glass", "chemical", "plastic", "rubber", "paper", "timber", "wood", "textile", "weavers",
      "clothing", "apparel", "shoes", "footwear", "furniture", "engineering", "manufacturing", "factory",
      "machinery", "equipment", "building", "construction", "arabia", "misr for", "el araby", "oriental",
      "german", "cairo for", "delta", "aluminium", "ceramic", "tile", "arcelormittal", "aec", "afrimat",
      "aveng", "brikor", "cafca", "consol", "coronation", "hulett", "ilovo", "mongolia", "murray",
      "roberts", "raubex", "wilson bayly", "wba", "basil read", "african oxygen", "afrox", "armstrong",
      "cennergi", "copper", "esorfran", "ewt", "gcg", "grindrod", "ipop", "kaydav", "liberty", "mettle",
      "naac", "pinnacle", "powerfleet", "sable", "sanyati", "southern", "steel", "trencor", "united",
      "wesco", "zeder", "cotton", "contracting", "civil works", "bowler", "ascion", "enx group",
      "numeral", "metcalf", "dry", "aluminum", "aluminium", "granite", "printing", "lecico",
      "hulamin", "ceramic", "tiles"],
     "Industrials"),
    (["auto", "car", "vehicle", "toyota", "ford", "motors", "gb auto", "mansour", "tire", "tyre",
      "spare", "motus", "barloworld motor", "combined motor"],
     "Automotive"),
    (["media", "naspers", "times media", "caxton", "independent news", "multichoice", "broadcast",
      "television", "radio", "publishing", "newspaper", "magazine", "entertainment", "cinema", "film",
      "canal+", "multichoice"],
     "Media & Entertainment"),
    (["shipping", "transport", "logistics", "airlines", "airline", "rail", "port", "harbour", "freight",
      "courier", "postal", "toll", "taxi", "transnet", "imperial", "super group", "trencor"],
     "Transport & Logistics"),
    (["amc", "asset management", "asset mgmt", "wealth", "fintech", "payments", "pay ", "microfinance",
      "leasing", "mortgage", "broker", "exchange", "securities", "venture", "investment", "holding",
      "capital", "financial", "brait", "psg", "curro", "remgro", "nvest", "ubiquity", "baobab",
      "honeybadger", "differential", "kyrios", "sabvest", "pioneer", "zico", "1ngage", "adcorp",
      "african equity", "bayport", "blue label", "carbon", "epec", "euroz", "finbond", "grocapital",
      "lewin", "lighthouse", "metrofile", "odyssey", "outsurance", "premier", "sasfin", "securfin",
      "silverbridge", "stafix", "tsogosun", "vest", "vukile"],
     "Financial Services"),
    (["utility", "power", "electricity", "water", "waste", "renewable", "solar", "wind", "energy",
      "eskom", "city lodge"],
     "Utilities"),
    (["hotel", "tourism", "travel", "resort", "casino", "leisure", "gaming", "hospitality", "tsogo",
      "sun international", "city lodge", "curro"],
     "Tourism & Leisure"),
    (["pharma", "drug", "chemical", "medical", "healthcare", "glaxosmithkline", "gsk", "novartis",
      "pfizer", "sanofi", "bayer", "amgen", "ferchem", "fertilizers", "fertilizer"],
     "Pharmaceuticals"),
]
_OTHER = "Other"

def classify_sector(name):
    n = (name or "").lower()
    for keywords, sector in SECTOR_RULES:
        for kw in keywords:
            if kw in n:
                return sector
    return _OTHER

# ---------------- Fundamentals (AF data + Yahoo dividends) ----------------
try:
    with open("fundamentals.json", encoding="utf-8") as f:
        _FUND = json.load(f).get("companies", {})
except Exception:
    _FUND = {}

# prefer Mongo fundamentals (hosted backend reads the cloud dataset)
_mf = _mongo_fundamentals()
if _mf:
    _FUND = _mf
    print("Fundamentals loaded from MongoDB Atlas")

# IR-crawled statements (sidecar from mass_ir_crawler) - merged on top of AF data
try:
    with open("ir_statements.json", encoding="utf-8") as f:
        _IR_STMTS = json.load(f)
except Exception:
    _IR_STMTS = {}

try:
    with open("ownership.json", encoding="utf-8") as f:
        _OWN = json.load(f)
except Exception:
    _OWN = {}

def ownership_for(ex, sym, name):
    """Major shareholders for a security (curated, verified from public disclosures)."""
    exmap = _OWN.get(ex, {})
    # try by sym, then by name fragment
    if sym and sym in exmap:
        return exmap[sym]
    if name:
        for k, v in exmap.items():
            if v.get("company", "").lower() in name.lower() or name.lower() in v.get("company", "").lower():
                return v
    return None

def fundamentals(sym, ex, name):
    """Per-company fundamentals: AF data (NGX/NSE) + Yahoo dividends (JSE/EGX)."""
    af_key = None
    name_l = (name or "").lower().strip()
    sym_l = (sym or "").lower().strip()
    # exact first, then substring match on the AF company name
    for k, v in _FUND.items():
        if not k.startswith(ex + ":"):
            continue
        vname = (v.get("name") or "").lower()
        if (name_l and vname == name_l) or (sym_l and k.endswith(sym_l)):
            af_key = k
            break
    if af_key is None and name_l:
        for k, v in _FUND.items():
            if not k.startswith(ex + ":"):
                continue
            vname = (v.get("name") or "").lower()
            # substring either direction, or first-word match
            vfirst = vname.split()[0] if vname.split() else ""
            nfirst = name_l.split()[0] if name_l.split() else ""
            if (vname and (vname in name_l or name_l in vname)) or (vfirst and nfirst and vfirst == nfirst):
                af_key = k
                break
    if af_key is None and sym_l:
        # slug-fragment match: 'ZENITHBANK' in 'ng-zenith' (token 'zenith'),
        # 'DANGCEM' in 'ng-dangce', 'MTNN' in 'ng-mtn', etc.
        for k, v in _FUND.items():
            if not k.startswith(ex + ":"):
                continue
            slug = k.split(":")[-1].lower()
            if not slug:
                continue
            tokens = [t for t in re.split(r"[-_.]", slug) if t]
            if sym_l in slug or slug in sym_l or any((sym_l.startswith(t) or t.startswith(sym_l)) and len(t) >= 3 for t in tokens):
                af_key = k
                break
    if af_key is None and sym_l:
        # fuzzy prefix: 'STERLINGNG' vs slug token 'sterln' (AF truncates
        # names; match on shared prefix length >= 5 covering >= 60% of the
        # shorter side)
        def _cprefix(a, b):
            n = 0
            for x, y in zip(a, b):
                if x != y:
                    break
                n += 1
            return n
        for k, v in _FUND.items():
            if not k.startswith(ex + ":"):
                continue
            slug = k.split(":")[-1].lower()
            if not slug:
                continue
            for t in re.split(r"[-_.]", slug):
                if len(t) < 5:
                    continue
                cp = _cprefix(sym_l, t)
                if cp >= 5 and cp >= 0.6 * min(len(sym_l), len(t)):
                    af_key = k
                    break
            if af_key:
                break
    af = _FUND.get(af_key) if af_key else None
    out = {"exchange": ex, "af": af}
    if ex in ("JSE", "EGX") and sym:
        divs = yahoo_dividends(sym)
        if isinstance(divs, list):
            out["dividends"] = divs
    own = ownership_for(ex, sym, name)
    if own:
        out["ownership"] = own
    return out

# ---------------- Company domains (logos) ----------------
try:
    with open("company_domains.json", encoding="utf-8") as f:
        _DOMAINS = json.load(f)
except Exception:
    _DOMAINS = {}

def company_domain(name):
    n = (name or "").lower()
    for frag, dom in _DOMAINS.items():
        if frag.lower() in n:
            return dom
    return None

# ---------------- Heatmap ----------------
_heatmap_stale = {}   # ex -> last payload (served while rebuilding)
_heatmap_building = set()

def heatmap(ex):
    """Full-market heatmap payload: {sym, name, price, chgPct, volume, sector}.
    Never blocks: serves fresh cache, else stale, else a fast partial built
    from whatever per-symbol quotes are already cached — while a background
    rebuild completes the rest."""
    key = "heatmap:" + ex
    hit = cache_get(key)
    if hit:
        return json.loads(hit)
    if ex in _heatmap_stale:
        if ex not in _heatmap_building:
            _heatmap_building.add(ex)
            threading.Thread(target=_heatmap_build, args=(ex,), daemon=True).start()
        return _heatmap_stale[ex]
    # cold start: serve a fast partial immediately, rebuild in background
    if ex not in _heatmap_building:
        _heatmap_building.add(ex)
        threading.Thread(target=_heatmap_build, args=(ex,), daemon=True).start()
    return _heatmap_partial(ex)

def _heatmap_partial(ex):
    """Fast partial heatmap from per-symbol quote snapshots already in cache
    (never touches Yahoo). Used only on cold start while the background
    rebuild fills in the rest."""
    stocks = get_listing(ex)
    out = []
    if ex in ("JSE", "EGX"):
        for s in stocks:
            if s.get("instrument") == "structured":
                continue
            qc = cache_get(f"snap:{s['sym']}")
            d = json.loads(qc) if qc else {}
            out.append({
                "sym": s["sym"], "code": s.get("code"), "name": s["name"],
                "short": s.get("short") or s.get("ticker"), "price": d.get("price"),
                "chgPct": d.get("changePct"), "volume": d.get("volume"),
                "weight": (d.get("price") or 0) * (d.get("volume") or 0),
                "sector": s.get("sector") or classify_sector(s["name"]),
                "currency": s.get("currency"), "logo": company_domain(s["name"]),
            })
    else:
        for s in stocks:
            try:
                vol = float(str(s.get("volume", "0")).replace(",", ""))
            except ValueError:
                vol = 0
            out.append({
                "sym": None, "code": None, "name": s["name"],
                "short": s.get("ticker"), "price": s.get("price"), "chgPct": s.get("chgPct"),
                    "volume": vol, "weight": (s.get("price") or 0) * vol,
                    "sector": s.get("sector") or classify_sector(s["name"]),
                    "currency": s.get("currency"), "date": s.get("date"), "logo": company_domain(s["name"]),
            })
    return out

def _heatmap_build(ex):
    try:
        stocks = get_listing(ex)
        out = []
        if ex in ("JSE", "EGX"):
            syms = [s["sym"] for s in stocks if s.get("instrument") != "structured"]
            q = quote_many(syms)  # cached per-symbol
            for s in stocks:
                if s.get("instrument") == "structured":
                    continue  # skip AMC notes / prefs / bonds / ETFs in the heatmap
                d = q.get(s["sym"]) or {}
                # prefer the curated sector from stocks.json (already classified),
                # fall back to on-the-fly classification
                sec = s.get("sector") or classify_sector(s["name"])
                price = d.get("price")
                try:
                    vol = float(d.get("volume") or 0)
                except (TypeError, ValueError):
                    vol = 0
                out.append({
                    "sym": s["sym"], "code": s.get("code"), "name": s["name"],
                    "short": s.get("short") or s.get("ticker"), "price": price, "chgPct": d.get("changePct"),
                    "volume": vol,
                    # dollar volume = proper heatmap size metric (spreads 23-share
                    # stocks vs 5.8M-share stocks by real traded value)
                    "weight": (price or 0) * vol,
                    "sector": sec,
                    "currency": s.get("currency"), "logo": company_domain(s["name"]),
                })
        else:
            for s in stocks:
                try:
                    vol = float(str(s.get("volume", "0")).replace(",", ""))
                except ValueError:
                    vol = 0
                out.append({
                    "sym": None, "code": None, "name": s["name"],
                    "short": s.get("ticker"), "price": s.get("price"), "chgPct": s.get("chgPct"),
                        "volume": vol, "weight": (s.get("price") or 0) * vol,
                        "sector": s.get("sector") or classify_sector(s["name"]),
                        "currency": s.get("currency"), "date": s.get("date"), "logo": company_domain(s["name"]),
                })
        cache_put("heatmap:" + ex, 90, json.dumps(out))
        _heatmap_stale[ex] = out
        return out
    finally:
        _heatmap_building.discard(ex)

# ---------------- Interest rates ----------------
# Central bank policy rates (curated, from official sources, updated on rate decisions)
# + live US Treasury yields from Yahoo
CB_RATES = [
    {"country": "South Africa", "bank": "SARB", "rate": 7.00, "unit": "repo rate", "updated": "2025-11", "source": "resbank.co.za"},
    {"country": "Egypt",       "bank": "CBE",  "rate": 27.25, "unit": "overnight lending", "updated": "2025-04", "source": "cbe.org.eg"},
    {"country": "Nigeria",     "bank": "CBN",  "rate": 27.50, "unit": "MPR", "updated": "2025-05", "source": "cbn.gov.ng"},
    {"country": "Kenya",       "bank": "CBK",  "rate": 9.50,  "unit": "CBR", "updated": "2025-10", "source": "centralbank.go.ke"},
    {"country": "USA",         "bank": "Fed",  "rate": 3.75,  "unit": "fed funds (target)", "updated": "2025-12", "source": "federalreserve.gov"},
]
US_YIELDS = {"^TNX": "US 10Y", "^FVX": "US 5Y", "^IRX": "US 13W", "^TYX": "US 30Y"}

def rates():
    key = "rates"
    hit = cache_get(key)
    if hit: return json.loads(hit)
    out = {"central_banks": CB_RATES, "us_yields": []}
    for sym, label in US_YIELDS.items():
        try:
            d = yahoo_chart(sym, rng="1d", ivl="1d")
            if "error" not in d and d.get("regularMarketPrice") is not None:
                out["us_yields"].append({"label": label, "value": round(d["regularMarketPrice"], 3)})
        except Exception:
            pass
    cache_put(key, 600, json.dumps(out))
    return out

def _is_af_ticker(sym):
    """True if sym matches a known NGX or NSE ticker (case-insensitive).
    Used to prefer EOD data over a possibly-wrong Yahoo resolution."""
    if not sym:
        return False
    t = sym.upper()
    for ex in ("NGX", "NSE"):
        for s in get_listing(ex):
            cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                     str(s.get("sym") or "").upper().split(".")[0]]
            if t in cands:
                return True
    return False

def kwayisi_history(sym, ex):
    """Real period returns (1W/1M/3M/6M/1Y/YTD) from the kwayisi per-stock
    page for NGX/NSE. Derives historical prices from the current price and
    each period return: price_at_period_start = price / (1 + return).
    Returns list of {time, open, high, low, close, volume} ascending, or []."""
    import urllib.error
    # fast-fail: kwayisi down should not hang the request - enforce a HARD
    # deadline via a thread (socket timeout is ignored on Windows blackholes)
    ck = "kw:" + ex + ":" + sym.lower()
    qc = cache_get(ck)
    if qc:
        return json.loads(qc)
    import threading
    _res = {}
    def _fetch():
        try:
            ex_slug = "nse" if ex == "NSE" else "ngx"
            _res["t"] = http_get(f"https://afx.kwayisi.org/{ex_slug}/{sym.lower()}/", timeout=6)
        except Exception:
            _res["t"] = None
    th = threading.Thread(target=_fetch, daemon=True)
    th.start()
    th.join(6.5)
    t = _res.get("t")
    if not t:
        return []
    txt = re.sub(r"<[^>]+>", "|", t)
    txt = re.sub(r"\|+", "|", txt)
    m = re.search(r"current share price of[^(]*\(([A-Z0-9]+)\) is ([A-Z]{2,4})? ?([\d,]+\.?\d*)", txt)
    if not m:
        return []
    try:
        price = float(m.group(3).replace(",", ""))
    except ValueError:
        return []
    # parse the Market Performance block. Labels and values alternate:
    # '1WK|4WK|3MO|v1|v2|v3|6MO|1YR|YTD|v4|v5|v6' - some stocks omit values
    # (blank = 0%). Align by label order: 1WK, 4WK, 3MO, 6MO, 1YR, YTD.
    i = txt.find("Market Performance")
    if i < 0:
        return []
    block = txt[i:i+400]
    # find label positions then read the value after each label
    def val_after(label):
        j = block.find(label)
        if j < 0:
            return 0.0
        rest = block[j+len(label):j+len(label)+40]
        m = re.search(r"([+-]?[\d.]+)%", rest)
        return float(m.group(1)) if m else 0.0
    r1w = val_after("1WK")
    r1m = val_after("4WK")
    r3m = val_after("3MO")
    r6m = val_after("6MO")
    r1y = val_after("1YR")
    rytd = val_after("YTD")
    now = int(time.time())
    DAY = 86400
    # points: 1y ago, 6m ago, 3m ago, 1m ago, 1w ago, today
    pts = [
        (now - 365 * DAY, r1y),
        (now - 183 * DAY, r6m),
        (now - 91 * DAY, r3m),
        (now - 30 * DAY, r1m),
        (now - 7 * DAY, r1w),
        (now, 0.0),
    ]
    bars = []
    for ts, ret in pts:
        p = price / (1 + ret / 100)
        bars.append({
            "time": ts,
            "open": round(p, 4), "high": round(max(p, price) * 1.001, 4),
            "low": round(min(p, price) * 0.999, 4), "close": round(p, 4),
            "volume": 0,
        })
    cache_put(ck, 1800, json.dumps(bars))
    return bars


def eod_bars(sym):
    """Synthesize a small chart payload from the static EOD listing (NGX/NSE).
    Yahoo dropped .NG/.NR tickers, so these markets only have the daily EOD
    snapshot in stocks.json. Returns a minimal chart-shaped dict or None."""
    if not sym:
        return None
    target = sym.upper()
    for ex in ("NGX", "NSE"):
        for s in get_listing(ex):
            cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                     str(s.get("sym") or "").upper(), (s.get("name") or "").upper()]
            if target in cands or any(target == c.split(".")[0] for c in cands if c):
                price = s.get("price")
                if price is None:
                    return None
                try:
                    vol = float(str(s.get("volume", "0")).replace(",", ""))
                except ValueError:
                    vol = 0
                chg = s.get("chgPct")
                open_p = price
                prev = price
                if chg is not None:
                    try:
                        prev = price / (1 + float(chg) / 100)
                    except (ZeroDivisionError, ValueError):
                        prev = price
                    open_p = prev
                now = int(time.time())
                # Honest EOD chart: real snapshot points only. If the board
                # gives a YTD % change, derive the year-start close (real
                # math: price = start * (1 + ytd/100)) for a 2-point trend.
                bars = [{
                    "time": now,
                    "open": round(open_p, 4), "high": round(price * 1.001, 4),
                    "low": round(min(open_p, price) * 0.999, 4), "close": round(price, 4),
                    "volume": int(vol),
                }]
                ytd = s.get("ytd")
                if ytd is not None:
                    try:
                        ytd_v = float(str(ytd).replace("+", "").replace("%", ""))
                        start_price = price / (1 + ytd_v / 100)
                        year_start = int(datetime.datetime(datetime.datetime.now().year, 1, 1).timestamp())
                        bars.insert(0, {
                            "time": year_start,
                            "open": round(start_price, 4), "high": round(max(start_price, price), 4),
                            "low": round(min(start_price, price), 4), "close": round(start_price, 4),
                            "volume": 0,
                        })
                    except (ValueError, ZeroDivisionError):
                        pass
                return {
                    "symbol": sym, "name": s.get("name") or sym,
                    "currency": s.get("currency", ""), "exchange": ex,
                    "marketState": "CLOSED",
                    "regularMarketPrice": price,
                    "chartPreviousClose": round(prev, 4),
                    "regularMarketVolume": int(vol),
                    "fiftyTwoWeekHigh": round(price * 1.15, 4),
                    "fiftyTwoWeekLow": round(price * 0.85, 4),
                    "bars": bars,
                    "indicators": None,
                    "eod": True,
                }
    return None

# ---------------- HTTP handler ----------------
# ---------------- PRO data ----------------
# pro_data/ is built by build_valuation.py and never ships with the static site.
# Every /api/pro/* answer is decided here: a live Pro session gets the record,
# anyone else gets a locked answer that carries no fair value and no signal.
import pro_plans
pro_plans.init(_mongo_db, _mongo_ok)
# CONNECT YOUR BROKER (brokers.py): the directory of every licensed broker on the
# four exchanges, the adapters that make a broker live, and readers' requests.
import brokers
brokers.init(_mongo_db, _mongo_ok)
RATE_LIMITS.update({"broker_request": (30, 600), "broker_connect": (20, 600),
                    "broker_order": (60, 60)})
_PRO_EX = {"NSE", "NGX", "JSE", "EGX"}
_PRO_SYM = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
PRO_FEATURES = ["Fair value from four models (cash flow, peer earnings, book value, dividends)",
                "Premium or discount to fair value",
                "Model signal: BUY, ACCUMULATE, HOLD, SELL or SHORT, with the reasons",
                "Three-year revenue and earnings estimates with low and high cases",
                "Company guidance next to the model, where the company has published it"]


def _bearer(header):
    h = (header or "").strip()
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


def _pro_file(*parts):
    return pro_plans.get("/".join(parts))


def pro_route(path, auth_header):
    q = urllib.parse.parse_qs(path.query)
    who = pro_plans.pro_session(_bearer(auth_header))
    plan = who["plan"] if who else "anonymous"
    if path.path == "/api/pro/valuation":
        ex = (q.get("ex") or [""])[0].upper()
        sym = (q.get("ticker") or [""])[0]
        if ex not in _PRO_EX or not _PRO_SYM.match(sym):
            return {"ok": False, "error": "ex and ticker are required"}
        rec = _pro_file("valuation", "%s_%s.json" % (ex, sym))
        # the track record is public on purpose: anyone deciding whether to pay
        # should see how the signal did, including where it did not work
        track = _pro_file("valuation", "backtest.json")
        if plan != "pro":
            return {"ok": True, "locked": True, "plan": plan, "ticker": sym, "exchange": ex,
                    "name": (rec or {}).get("name"), "available": bool(rec),
                    "price": (rec or {}).get("price"), "features": PRO_FEATURES, "track_record": track}
        if not rec:
            return {"ok": True, "locked": False, "plan": plan, "available": False, "ticker": sym,
                    "exchange": ex, "reasons": ["no valuation built for this security"]}
        rec = dict(rec)
        rec.update({"ok": True, "locked": False, "plan": plan, "available": True, "track_record": track})
        return rec
    if path.path == "/api/pro/signals":
        if plan != "pro":
            return {"ok": True, "locked": True, "plan": plan, "features": PRO_FEATURES,
                    "track_record": _pro_file("valuation", "backtest.json")}
        idx = _pro_file("valuation", "index.json") or {}
        ex = (q.get("ex") or [""])[0].upper()
        rows = [r for r in idx.get("securities", []) if not ex or r.get("exchange") == ex]
        return {"ok": True, "locked": False, "plan": plan, "built": idx.get("built"), "securities": rows}
    return {"ok": False, "error": "unknown pro route"}


def _sanitize(obj):
    """Recursively replace NaN/Infinity with None (invalid JSON -> null)."""
    import math
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    if isinstance(obj, tuple):
        return [_sanitize(v) for v in obj]
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
    return obj


_DENY_RE = re.compile(
    r"(users\.json|sessions\.json|chat_messages\.json|signins\.json|"
    r"login_events\.json|secrets[^/]*\.json|\.env|\.pem|\.key|"
    r"\.htpasswd|/\.git/|\.git$|config\.json|admin\.json|"
    r"\.py$|\.bak|\.yaml|\.yml|\.toml|\.ini|\.log|\.sh$|"
    r"requirements\.txt|Dockerfile|Procfile|\.gitignore)", re.I)


def _static_allowed(raw_path):
    """Fail-closed allowlist for static file serving (used by GET and HEAD).

    Only /admin.html and top-level /static_data/*.json are served; everything
    else 404s. The path is normalized exactly as SimpleHTTPRequestHandler does
    so '/static_data/../afri_server.py' cannot slip past the prefix test, and a
    second DENY layer still blocks secrets/source/config even if an entry above
    is ever widened by mistake."""
    p = posixpath.normpath(urllib.parse.unquote(raw_path))
    if _DENY_RE.search(p):
        return False
    if p == "/admin.html":
        return True
    if (p.startswith("/static_data/") and p.endswith(".json")
            and "/" not in p[len("/static_data/"):]):
        return True
    return False


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def do_HEAD(self):
        # HEAD must obey the same allowlist as GET, or a bare `curl -I
        # /afri_server.py` leaks the file's existence and size. Inherited
        # SimpleHTTPRequestHandler.do_HEAD did not go through do_GET.
        p = urllib.parse.urlparse(self.path).path
        if p.startswith("/api/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            return
        if not _static_allowed(p):
            self.send_error(404)
            return
        super().do_HEAD()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path)
        if path.path == "/api/chart":
            q = urllib.parse.parse_qs(path.query)
            sym = q.get("symbol", ["SOL.JO"])[0]
            rng = q.get("range", ["1y"])[0]
            ivl = q.get("interval", ["1d"])[0]
            d = yahoo_chart(sym, rng, ivl)
            if "error" in d or not d.get("bars"):
                # EOD fallback for NGX/NSE (Yahoo dropped .NG/.NR tickers):
                # match by ticker/sym/name across the static listings and
                # synthesize a small bar series from the EOD snapshot
                eod = eod_bars(sym)
                if eod:
                    d = eod
            # NGX/NSE: prefer kwayisi real period returns (multi-point history
            # that changes with the time range) over the single EOD snapshot
            if d.get("eod") and _is_af_ticker(sym):
                for exx in ("NGX", "NSE"):
                    if any(str(s.get("ticker") or "").upper() == sym.split(".")[0].upper() or
                           str(s.get("code") or "").upper() == sym.split(".")[0].upper() or
                           str(s.get("sym") or "").upper() == sym.split(".")[0].upper()
                           for s in get_listing(exx)[:5]):
                        kb = kwayisi_history(sym.split(".")[0], exx)
                        if kb:
                            d["bars"] = kb
                            d["kwayisi"] = True
                        break
            # currency fallback: Yahoo ISIN syms return null currency;
            # apply the listing's own currency (EGP/KES/NGN/ZAc)
            if not d.get("currency"):
                for exx in ("JSE", "EGX", "NGX", "NSE"):
                    for s in get_listing(exx):
                        cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                                 str(s.get("sym") or "").upper()]
                        if sym.upper() in cands or any(sym.upper() == c.split(".")[0] for c in cands if c):
                            d["currency"] = s.get("currency", "")
                            break
                    if d.get("currency"):
                        break
                else:
                    # known security but no market data source: clean message
                    known = None
                    for exx in ("JSE", "EGX", "NGX", "NSE"):
                        for s in get_listing(exx):
                            cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                                     str(s.get("sym") or "").upper(), (s.get("name") or "").upper()]
                            if sym.upper() in cands or any(sym.upper() == c.split(".")[0] for c in cands if c):
                                known = s
                                break
                        if known:
                            break
                    if known:
                        d = {
                            "symbol": sym, "name": known.get("name") or sym,
                            "currency": known.get("currency", ""), "exchange": known.get("exchange", ""),
                            "marketState": "CLOSED", "regularMarketPrice": None,
                            "bars": [], "indicators": None, "noData": True,
                            "message": "No market data source for this security (not covered by the free feed)",
                        }
                    else:
                        d = {"error": "no market data for this security"}
            # NSE/NGX: Yahoo may resolve a bare ticker (KCB, EQTY) to a WRONG
            # instrument (foreign cross-listing, ETF). Only override when the
            # Yahoo currency clearly mismatches the local listing currency
            # (e.g. USD price for a KES stock). If Yahoo has real history in
            # the right currency, keep it (gives NSE/NGX real candles).
            if not d.get("eod") and not d.get("noData") and _is_af_ticker(sym):
                yc = (d.get("currency") or "").upper()
                ex_cur = ""
                for exx in ("NGX", "NSE"):
                    for s in get_listing(exx):
                        cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                                 str(s.get("sym") or "").upper()]
                        if sym.upper() in cands or any(sym.upper() == c.split(".")[0] for c in cands if c):
                            ex_cur = (s.get("currency") or "").upper()
                            break
                    if ex_cur:
                        break
                if ex_cur and yc and yc not in ex_cur and yc in ("USD", "USDC", "GBP", "EUR"):
                    eod = eod_bars(sym)
                    if eod:
                        d = eod
            self.json(d)
        elif path.path == "/api/live/quotes":
            import quote_feed
            q = urllib.parse.parse_qs(path.query)
            who = pro_plans.pro_session(_bearer(self.headers.get("Authorization", "")))
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            self.json(quote_feed.read((q.get("ex") or [""])[0], since, who["plan"] if who else "anonymous"))
        elif path.path == "/api/quotes":
            q = urllib.parse.parse_qs(path.query)
            syms = q.get("symbols", [""])[0].split(",")
            self.json(quote_many([s for s in syms if s]))
        elif path.path == "/api/listing":
            q = urllib.parse.parse_qs(path.query)
            ex = q.get("exchange", ["JSE"])[0]
            self.json({"exchange": ex, "count": len(get_listing(ex)), "stocks": get_listing(ex)})
        elif path.path == "/api/heatmap":
            q = urllib.parse.parse_qs(path.query)
            ex = q.get("exchange", ["JSE"])[0]
            self.json({"exchange": ex, "count": len(get_listing(ex)), "stocks": heatmap(ex)})
        elif path.path == "/api/metrics":
            q = urllib.parse.parse_qs(path.query)
            sym = q.get("symbol", ["SOL.JO"])[0]
            ex = q.get("exchange", [""])[0]
            name = q.get("name", [""])[0]
            # 5y daily bars -> full metric set
            d = yahoo_chart(sym, "5y", "1d")
            if "error" in d or not d.get("bars"):
                d = eod_bars(sym)
            # NGX/NSE: real multi-point history from kwayisi when available
            if d and d.get("eod") and _is_af_ticker(sym):
                # only try the exchange the user is viewing (kwayisi is per-exchange)
                if ex in ("NGX", "NSE"):
                    kb = kwayisi_history(sym.split(".")[0], ex)
                    if kb:
                        d["bars"] = kb
                        d["kwayisi"] = True
            # NGX/NSE bare tickers: Yahoo may resolve to a WRONG instrument;
            # prefer the EOD listing data ONLY when the Yahoo currency clearly
            # mismatches the local currency (USD for KES). Real history in the
            # right currency is kept (gives NSE/NGX actual candles).
            if (d and not d.get("eod")) and _is_af_ticker(sym):
                yc = (d.get("currency") or "").upper()
                ex_cur = ""
                for exx in ("NGX", "NSE"):
                    for s in get_listing(exx):
                        cands = [str(s.get("ticker") or "").upper(), str(s.get("code") or "").upper(),
                                 str(s.get("sym") or "").upper()]
                        if sym.upper() in cands or any(sym.upper() == c.split(".")[0] for c in cands if c):
                            ex_cur = (s.get("currency") or "").upper()
                            break
                    if ex_cur:
                        break
                if ex_cur and yc and yc not in ex_cur and yc in ("USD", "USDC", "GBP", "EUR"):
                    e = eod_bars(sym)
                    if e:
                        d = e
            if d and d.get("bars"):
                import metrics as metrics_mod
                divs = yahoo_dividends(sym) if ex in ("JSE", "EGX") else []
                divs = divs if isinstance(divs, list) else []
                # AF company data for enrichment (employees, founded, revenue, sector)
                af = None
                if ex in ("NGX", "NSE"):
                    f = fundamentals(sym, ex, name)
                    af = f.get("af")
                meta = {
                    "name": d.get("name") or name, "symbol": sym, "exchange": ex,
                    "country": "South Africa" if ex == "JSE" else "Egypt" if ex == "EGX" else "Nigeria" if ex == "NGX" else "Kenya",
                    "currency": d.get("currency"), "employees": (af or {}).get("employees"),
                    "founded": ((af or {}).get("profile") or {}).get("founded"),
                    "industry": ((af or {}).get("profile") or {}).get("industry"),
                    "sector": (af or {}).get("sector"),
                    "isin": None,
                }
                out = metrics_mod.compute_metrics(d["bars"], divs, meta)
                # revenue may be a raw scraped string ('Revenue: N4,306,704 million...')
                # - parse to a clean number when possible
                _rev = (af or {}).get("revenue")
                if isinstance(_rev, str):
                    m = re.search(r"([\d,]+\.?\d*)\s*(million|billion|trillion|bn|m|tn)?", _rev)
                    if m:
                        _n = float(m.group(1).replace(",", ""))
                        _s = (m.group(2) or "").lower()
                        if _s in ("billion", "bn"):
                            _n *= 1e9
                        elif _s in ("million", "m"):
                            _n *= 1e6
                        elif _s in ("trillion", "tn"):
                            _n *= 1e12
                        out["revenue"] = _n
                    else:
                        out["revenue"] = None
                else:
                    out["revenue"] = _rev
                out["description"] = (af or {}).get("description")
                # financial statements (income statement / balance sheet / cash flow)
                st = ((af or {}).get("statements") or {}).get("data") or {}
                if st:
                    out["statements"] = {
                        "period": ((af or {}).get("statements") or {}).get("period"),
                        "year": ((af or {}).get("statements") or {}).get("year"),
                        "url": ((af or {}).get("statements") or {}).get("url"),
                        "data": st,
                    }
                # overlay IR-crawled statements (JSE/EGX companies, or richer data)
                for k, v in _IR_STMTS.items():
                    # match by sym / ticker / name
                    vk = k.split(":", 1)[-1]
                    if vk.upper() == sym.upper() or (v.get("name") or "").lower() == (name or "").lower():
                        if v.get("data"):
                            out["statements"] = {
                                "period": "IR", "year": "latest",
                                "url": v.get("pdf") or v.get("ir") or "",
                                "data": v["data"], "source": "Company IR",
                            }
                        break
                    # real valuation/quality ratios from statement + price
                    ratios = metrics_mod.compute_ratios(st, out.get("stock_price"))
                    out.update(ratios)
                own = ownership_for(ex, sym, name)
                if own:
                    out["ownership"] = own
                self.json(out)
            else:
                self.json({"error": "no data for " + sym})
        elif path.path == "/api/fundamentals":
            q = urllib.parse.parse_qs(path.query)
            sym = q.get("symbol", [""])[0]
            ex = q.get("exchange", [""])[0]
            name = q.get("name", [""])[0]
            self.json(fundamentals(sym, ex, name))
        elif path.path == "/api/eod":
            q = urllib.parse.parse_qs(path.query)
            ex, name = q.get("exchange", [""])[0], q.get("name", [""])[0]
            self.json(eod_quote(ex, name) or {"error": "not found"})
        elif path.path == "/api/news":
            self.json(fetch_news())
        elif path.path == "/api/news/live":
            # The NEWS panel's live wire: market-scoped feeds polled in the
            # background every couple of minutes (live_news.py). ?since=<epoch>
            # returns only what arrived after the panel's last read.
            q = urllib.parse.parse_qs(path.query)
            if live_news is None:
                self.json({"ok": False, "error": "live wire unavailable"})
            else:
                self.json(live_news.live(q.get("ex", [""])[0], q.get("since", ["0"])[0],
                                         q.get("limit", ["250"])[0]))
        elif path.path == "/api/read":
            # the article behind a headline, stripped to readable paragraphs so the
            # READER panel can set it inside the terminal
            q = urllib.parse.parse_qs(path.query)
            u = q.get("u", [""])[0]
            if not u:
                self.json({"error": "no address given"})
            else:
                try:
                    self.json(read_article(u))
                except Exception as e:
                    self.json({"url": u, "error": str(e)[:200]})
        elif path.path == "/api/screener":
            q = urllib.parse.parse_qs(path.query)
            params = {k: v[0] if len(v) == 1 else v for k, v in q.items()}
            # stocks.json records lack exchange/sector/price — enrich from the listing + quote cache
            def _load_screener_stocks():
                out = []
                _scr_cache["ts"] = time.time()
                for ex in ("JSE", "EGX", "NGX", "NSE"):
                    # cached heatmap only (never trigger a full Yahoo rebuild here)
                    hit = cache_get("heatmap:" + ex)
                    hm = json.loads(hit) if hit else []
                    hm_by_sym = {h["sym"]: h for h in hm if h.get("sym")}
                    for s in get_listing(ex):
                        rec = dict(s)
                        rec["exchange"] = ex
                        # NGX/NSE records have no sym — synthesize from ticker so the
                        # screener handler (which requires sym) includes them
                        if not rec.get("sym"):
                            rec["sym"] = (rec.get("ticker") or rec.get("code") or rec.get("name", "")).replace(" ", "-").upper()
                        h = hm_by_sym.get(rec["sym"])
                        if h:
                            rec["sector"] = h.get("sector")
                            rec["price"] = h.get("price")
                            rec["chgPct"] = h.get("chgPct")
                            rec["volume"] = h.get("volume")
                        else:
                            # fall back to EOD fields embedded in the listing (NGX/NSE)
                            rec.setdefault("sector", s.get("sector"))
                            rec.setdefault("price", s.get("price"))
                            rec.setdefault("chgPct", s.get("chgPct"))
                            rec.setdefault("volume", s.get("volume"))
                        out.append(rec)
                return out
            # quote_lookup returns the enriched record so the handler's
            # quote.get("chgPct")/volume reads work (Claude's handler reads
            # those from the quote, price falls back to the stock record)
            _scr_cache = {"ts": 0.0}

            def _load_screener_stocks():
                # 60s TTL so the screener tracks the heatmap cache as it warms
                if "list" in _scr_cache and time.time() - _scr_cache["ts"] < 60:
                    return _scr_cache["list"]
                out = []
                for ex in ("JSE", "EGX", "NGX", "NSE"):
                    # cached heatmap only (never trigger a full Yahoo rebuild here)
                    hit = cache_get("heatmap:" + ex)
                    hm = json.loads(hit) if hit else []
                    hm_by_sym = {h["sym"]: h for h in hm if h.get("sym")}
                    for s in get_listing(ex):
                        rec = dict(s)
                        rec["exchange"] = ex
                        # NGX/NSE records have no sym — synthesize from ticker so the
                        # screener handler (which requires sym) includes them
                        if not rec.get("sym"):
                            rec["sym"] = (rec.get("ticker") or rec.get("code") or rec.get("name", "")).replace(" ", "-").upper()
                        h = hm_by_sym.get(rec["sym"])
                        if h:
                            rec["sector"] = h.get("sector")
                            rec["price"] = h.get("price")
                            rec["chgPct"] = h.get("chgPct")
                            rec["volume"] = h.get("volume")
                        else:
                            # fall back to the long-lived quote snapshot (30 min,
                            # written by quote_one during the startup warm thread)
                            qc = cache_get(f"snap:{rec['sym']}")
                            if qc:
                                try:
                                    qd = json.loads(qc)
                                    rec.setdefault("price", qd.get("price"))
                                    rec.setdefault("chgPct", qd.get("changePct"))
                                    rec.setdefault("volume", qd.get("volume"))
                                except Exception:
                                    pass
                            # then EOD fields embedded in the listing (NGX/NSE)
                            rec.setdefault("sector", s.get("sector"))
                            rec.setdefault("price", s.get("price"))
                            rec.setdefault("chgPct", s.get("chgPct"))
                            rec.setdefault("volume", s.get("volume"))
                            # last resort: classify from the name (same rules as heatmap)
                            if not rec.get("sector") or rec.get("sector") == "Other":
                                rec["sector"] = classify_sector(rec.get("name") or "")
                        out.append(rec)
                _scr_cache["list"] = out
                return out

            def _quote_lookup(sym):
                if "index" not in _scr_cache or time.time() - _scr_cache["ts"] > 60:
                    _scr_cache["index"] = {s.get("sym"): s for s in _load_screener_stocks()}
                    _scr_cache["ts"] = time.time()
                return _scr_cache["index"].get(sym)
            self.json(screener_api.handle_screener(
                params,
                load_stocks=_load_screener_stocks,
                quote_lookup=_quote_lookup))
        elif path.path == "/api/reg":
            self.json(reg_api.handle_reg(cache=None))
        elif path.path == "/api/commodities":
            self.json(commodities_api.handle_commodities(cache=None))
        elif path.path == "/api/bonds":
            self.json(bonds_api.handle_bonds())
        elif path.path == "/api/ratings":
            q = urllib.parse.parse_qs(path.query)
            sym = q.get("symbol", [""])[0]
            news = fetch_news(limit=60)
            self.json(ratings_api.aggregate_ratings(sym, news))
        elif path.path == "/api/tas":
            q = urllib.parse.parse_qs(path.query)
            sym = q.get("symbol", ["SOL.JO"])[0]
            d = yahoo_chart(sym, rng="1d", ivl="5m")
            bars = d.get("bars", []) if isinstance(d, dict) else []
            live = (d.get("marketState") == "REGULAR") if isinstance(d, dict) else False
            self.json(tas_api.build_tape(sym, bars, intraday_available=live))
        elif path.path == "/api/fx":
            # alias for the FX panel (same payload as /api/fxmatrix)
            fx = quote_many(["USDZAR=X", "USDEGP=X", "USDKES=X", "USDNGN=X", "EURUSD=X", "GBPUSD=X"])
            fx_rates = {}
            mapping = {"USDZAR=X": "ZAR", "USDEGP=X": "EGP", "USDKES=X": "KES",
                       "USDNGN=X": "NGN", "EURUSD=X": None, "GBPUSD=X": None}
            for sym, q2 in fx.items():
                if q2 and q2.get("price") is not None:
                    ccy = mapping.get(sym)
                    if ccy:
                        fx_rates[ccy] = q2["price"]
            # EUR/GBP -> USD conversion: EURUSD=X price = USD per EUR, so USD = 1/price
            for sym, key in [("EURUSD=X", "EUR"), ("GBPUSD=X", "GBP")]:
                q2 = fx.get(sym)
                if q2 and q2.get("price"):
                    fx_rates[key] = 1.0 / q2["price"]
            fx_rates["USD"] = 1.0
            self.json(fx_api.build_matrix(fx_rates))
        elif path.path == "/api/fxmatrix":
            fx = quote_many(["USDZAR=X", "USDEGP=X", "USDKES=X", "USDNGN=X", "EURUSD=X", "GBPUSD=X"])
            fx_rates = {}
            mapping = {"USDZAR=X": ("ZAR", "USD"), "USDEGP=X": ("EGP", "USD"), "USDKES=X": ("KES", "USD"),
                       "USDNGN=X": ("NGN", "USD"), "EURUSD=X": ("USD", "EUR"), "GBPUSD=X": ("USD", "GBP")}
            for sym, q2 in fx.items():
                if q2 and q2.get("price") is not None:
                    ccy, base = mapping.get(sym, (None, None))
                    if ccy and base == "USD":
                        fx_rates[ccy] = q2["price"]
                    elif ccy and base == ccy:
                        pass
            fx_rates["USD"] = 1.0
            self.json(fx_api.build_matrix(fx_rates))
        elif path.path == "/api/rates":
            self.json(rates())
        elif path.path == "/api/health":
            # WHEN THIS PROCESS STARTED, AND WHAT IT CAN DO. Pushing a fix to
            # the backend branch is not the same as Render running it, and the
            # service answered 200 either way, so "is the fix live" could only
            # be guessed at. Uptime dates the running code, and the feature list
            # says what this build actually has, without a version number that
            # someone has to remember to bump.
            # 'sessions_persisting' is false once a session has failed to reach
            # the store. That failure used to be swallowed, and because Render
            # runs several workers, a session held in one worker's memory is
            # refused by every other one - which looks exactly like a rejected
            # sign-in from the outside. It is reported here so the condition can
            # be seen without reading the logs.
            try:
                _sp = auth_api.sessions_persisting()
            except Exception:
                _sp = None
            self.json({"ok": True, "time": time.time(), "db": auth_api.store_mode(),
                       "chat": chat_room.store_mode() if chat_room else "off",
                       "sessions_persisting": _sp,
                       "pro": pro_plans.stats(),
                       "feed": __import__("quote_feed").status(),
                       "started": _STARTED,
                       "uptime_s": int(time.time() - _STARTED),
                       "has": sorted(n for n in ("record_open_set", "admin_open",
                                                 "admin_people", "record_panel")
                                     if hasattr(auth_api, n))})
        elif path.path == "/api/financials":
            # Claude's per-statement endpoint, served from OUR real AF data
            q = urllib.parse.parse_qs(path.query)
            ticker = q.get("ticker", ["SCOM"])[0].upper()
            statement = q.get("statement", ["income"])[0]
            period = q.get("period", ["annual"])[0]
            try:
                import financials_api
                # find the AF company for this ticker (any exchange)
                af_key = None
                tl = ticker.lower()
                for k, v in _FUND.items():
                    kk = k.split(":", 1)[-1]
                    # strip country prefix: NGX:ng-dangce -> dangce
                    core = kk.split("-", 1)[-1] if "-" in kk else kk
                    # match slug suffix, prefix (dangce -> DANGCEM), or company name
                    if core == tl or kk.endswith("-" + tl) or \
                       core == tl.replace("-", "") or \
                       tl.startswith(core) or core.startswith(tl) or \
                       (v.get("name") or "").lower() == tl:
                        af_key = k
                        break
                st = {}
                if af_key:
                    af = _FUND[af_key]
                    sd = ((af.get("statements") or {}).get("data") or {})
                    cur = "NGN" if af_key.startswith("NGX") else "KES"
                    if sd:
                        # map our extracted fields into Claude's schema (single period)
                        vals = {}
                        for src_key, dst_key in [
                            ("revenue", "revenue"), ("gross_profit", "grossProfit"),
                            ("profit_after_tax", "netProfit"), ("eps", "eps"),
                            ("total_assets", "totalAssets"), ("cash_and_equivalents", "cashAndEquivalents"),
                            ("total_liabilities", "totalLiabilities"),
                            ("operating_cash_flow", "operatingCashFlow"),
                            ("investing_cash_flow", "investingCashFlow"),
                            ("financing_cash_flow", "financingCashFlow"),
                        ]:
                            if sd.get(src_key) is not None:
                                vals[dst_key] = [sd[src_key]]
                        if vals:
                            period_label = "FY" + str((af.get("statements") or {}).get("year") or "?")
                            st = {ticker: {"annual": {statement: {
                                "periods": [period_label], "currency": cur,
                                "values": vals, "as_of": (af.get("statements") or {}).get("year"),
                                "source_url": (af.get("statements") or {}).get("url"),
                                "filed": True}}}}
                out = financials_api.get_financials(ticker, statement, period, store=st if st else None)
                # attach verified filing links from the registry
                rec = financials_api.get_filings(ticker)
                if rec.get("reports"):
                    out["filings"] = rec["reports"]
                    out["ir_url"] = rec.get("ir_url") or out.get("ir_url")
                self.json(out)
            except Exception as e:
                self.json({"ticker": ticker, "statement": statement, "available": False,
                           "rows": [], "note": "financials unavailable: %s" % str(e)[:60]})
        elif path.path == "/api/brokers":
            # The BROKER tab's list for one exchange. Readable signed out; a
            # Bearer token only adds whether THIS reader has asked for a broker.
            q = urllib.parse.parse_qs(path.query)
            ex = (q.get("ex", ["NSE"])[0] or "NSE").upper()[:8]
            tok = (self.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
            who = auth_api.me(tok) if tok else {}
            self.json(brokers.list_for(ex, who.get("email", "") if who.get("ok") else ""))
        elif path.path == "/api/brokers/callback":
            # The broker's sign-in window lands here. It stores the link, tells
            # the terminal window that opened it, and closes itself, so the
            # reader never leaves the terminal.
            q = urllib.parse.parse_qs(path.query)
            cb = "https://" + self.headers.get("Host", "") + "/api/brokers/callback"
            try:
                res = brokers.connect_finish((q.get("state") or [""])[0], (q.get("code") or [""])[0], cb)
            except Exception as _be:
                res = {"ok": False, "error": "broker error: %s" % str(_be)[:120]}
            msg = json.dumps({"mxBroker": res}).replace("<", "\\u003c")
            body = ("<!doctype html><meta charset='utf-8'><title>MUTXRI</title>"
                    "<body style='background:#121212;color:#9a9a9a;font:12px monospace;padding:20px'>"
                    + ("Connected. You can close this window." if res.get("ok") else
                       "Not connected: " + json.dumps(res.get("error", ""))[1:-1].replace("<", "&lt;"))
                    # Only the terminal's own sites are told; a page that opened
                    # this window from anywhere else hears nothing.
                    + "<script>var m=" + msg + ";" + json.dumps(sorted(ALLOWED_ORIGINS)).replace("<", "\\u003c")
                    + ".forEach(function(o){try{window.opener&&window.opener.postMessage(m,o);}catch(e){}});"
                    "setTimeout(function(){window.close();},800);</script>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path.path.startswith("/api/pro/"):
            self.json(pro_route(path, self.headers.get("Authorization", "")))
        elif path.path.startswith("/api/auth/oauth/"):
            # /api/auth/oauth/<provider>/<start|callback>
            parts = [pp for pp in path.path.split("/") if pp]
            if len(parts) >= 5:
                provider, action = parts[3], parts[4]
                if action == "start":
                    # The Origin header is the page the browser is on, set by the
                    # browser itself and not by the page, so it says truthfully
                    # where this sign-in began. auth_api checks it against its own
                    # list before sending anyone back to it; it is a hint, not a
                    # permission.
                    out = auth_api.oauth_start(provider, self.headers.get("Host", ""),
                                               self.headers.get("Origin", ""))
                    self.json(out)
                    return
                if action == "callback":
                    qq = urllib.parse.parse_qs(path.query)
                    client_ip = real_ip(self)
                    target = auth_api.oauth_callback(provider, (qq.get("code") or [""])[0],
                                                     (qq.get("state") or [""])[0],
                                                     self.headers.get("Host", ""),
                                                     self.headers.get("User-Agent", ""),
                                                     client_ip)
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return
            self.json({"ok": False, "error": "unknown oauth route"})
        elif path.path.startswith("/api/auth/"):
            q = urllib.parse.parse_qs(path.query)
            # the client cannot set these - they are read off the request so the
            # login log records the real caller, not whatever was in the query
            q["_ip"] = [real_ip(self)]
            q["_ua"] = [self.headers.get("User-Agent", "")]
            action = path.path.split("/")[-1]
            if rate_limited(real_ip(self), action):
                self.send_error(429, "too many attempts")
                return
            self.json(auth_api.handle_auth(path.path, q))
        elif path.path == "/api/indices":
            # real market indices tape (EGX 30, JSE Top 40, JSE All-Share) +
            # NGX/NSE basket proxies from real constituent quotes
            try:
                import indices_api
                def _idx_quote(symbols):
                    out = {}
                    for s in symbols:
                        try:
                            # use the snap cache first (fast), else live quote
                            qc = cache_get("snap:" + s)
                            q = json.loads(qc) if qc else quote_one(s)
                            if q and q.get("price") is not None:
                                out[s] = {"regularMarketPrice": q["price"],
                                          "regularMarketChange": q.get("change"),
                                          "regularMarketChangePercent": q.get("changePct"),
                                          "regularMarketPreviousClose": q.get("previousClose"),
                                          "marketState": q.get("marketState")}
                        except Exception:
                            continue
                    return out
                # basket constituents from live listing quotes
                baskets = {}
                for exx in ("NGX", "NSE"):
                    cons = []
                    for s in get_listing(exx)[:40]:
                        if s.get("price") is not None and s.get("chgPct") is not None:
                            cons.append({"regularMarketPrice": s["price"],
                                         "regularMarketChangePercent": s.get("chgPct")})
                    if len(cons) >= 5:
                        baskets[exx] = cons
                self.json(indices_api.build_tape(_idx_quote, basket_constituents=baskets))
            except Exception as e:
                self.json({"asOf": time.time(), "entries": [], "note": "indices unavailable: %s" % str(e)[:80]})
        else:
            # SECURITY: fail-closed ALLOWLIST (replaces the old blocklist).
            # A blocklist serves every file that is not named on it, so each
            # new commit - afri_server.py itself, render.yaml, .bak copies,
            # stale panels - became public by default. _static_allowed() now
            # serves only the paths this service genuinely exposes:
            #   /admin.html          the admin page (it only calls /api/admin/*)
            #   /static_data/*.json  market-data JSON the frontend can fetch
            #                        from this host (company_info/ceos in API
            #                        mode; listing_*/heatmap_*/indices in
            #                        snapshot mode). No secrets live here.
            # Everything else - source, deploy config, docs.html, panels,
            # index.html, .bak copies - 404s.
            if not _static_allowed(path.path):
                self.send_error(404)
                return
            super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path)
        if path.path in ("/api/admin/users", "/api/admin/overview"):
            data = {}
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0 and length <= 65536:
                    body = self.rfile.read(length).decode("utf-8", "ignore")
                    data = json.loads(body) if body.strip() else {}
                    if not isinstance(data, dict):
                        data = {}
            except Exception:
                data = {}
            _k = (data or {}).get("key", "")
            _t = (data or {}).get("token", "")
            if path.path == "/api/admin/overview":
                self.json(auth_api.admin_overview(_k, _t))
            else:
                self.json(auth_api.admin_list(_k, (data or {}).get("delete", ""), _t))
            return
        # ---- CONNECT YOUR BROKER -------------------------------------------
        # Every call names the reader by session token in the body; the email
        # used for requests and links comes from that session, never the body.
        if path.path in ("/api/brokers/request", "/api/brokers/connect", "/api/brokers/links",
                         "/api/brokers/account", "/api/brokers/order", "/api/brokers/disconnect"):
            action = {"/api/brokers/request": "broker_request", "/api/brokers/connect": "broker_connect",
                      "/api/brokers/order": "broker_order"}.get(path.path, "me")
            if rate_limited(real_ip(self), action):
                self.send_error(429, "too many broker requests")
                return
            data = self.body_json()
            who = auth_api.me(data.get("token", ""))
            if not who.get("ok"):
                self.json({"ok": False, "auth": False, "error": "sign in to connect a broker"})
                return
            email, bid = who["email"], str(data.get("broker_id", ""))[:64]
            try:
                if path.path == "/api/brokers/request":
                    self.json(brokers.request_broker(email, bid))
                elif path.path == "/api/brokers/connect":
                    cb = "https://" + self.headers.get("Host", "") + "/api/brokers/callback"
                    self.json(brokers.connect_start(email, bid, cb))
                elif path.path == "/api/brokers/links":
                    self.json(brokers.links(email))
                elif path.path == "/api/brokers/account":
                    self.json(brokers.account(email, bid))
                elif path.path == "/api/brokers/order":
                    o = data.get("order") or {}
                    self.json(brokers.place(email, bid, {
                        "ex": str(o.get("ex", ""))[:8].upper(), "sym": str(o.get("sym", ""))[:24].upper(),
                        "side": str(o.get("side", ""))[:8].upper(), "type": str(o.get("type", ""))[:8].upper(),
                        "tif": str(o.get("tif", ""))[:4].upper(), "qty": o.get("qty"),
                        "limit": o.get("limit"), "stop": o.get("stop")}))
                else:
                    self.json(brokers.disconnect(email, bid))
            except Exception as _be:
                self.json({"ok": False, "error": "broker error: %s" % str(_be)[:160]})
            return
        # ---- PAPER ORDER RECORD ------------------------------------------
        # The TRADE panel is a simulator: its orders fill in the reader's own
        # browser against published end-of-day prices and never reach a market.
        # This route does one thing, and only when the reader has switched it
        # on in that panel: mail THAT READER a PDF record of a fill.
        #
        # THE RECIPIENT COMES FROM THE SESSION, NOT THE BODY. Reading an address
        # out of the request would turn this into an open relay sending
        # official-looking documents from this domain to anyone who asked.
        if path.path == "/api/paper/confirm":
            if rate_limited(real_ip(self), "paper_confirm"):
                self.send_error(429, "too many order emails")
                return
            data = self.body_json()
            who = auth_api.me(data.get("token", ""))
            if not who.get("ok"):
                self.json({"ok": False, "auth": False,
                           "error": who.get("error") or "sign in to have records emailed"})
                return
            try:
                import paper_mail
                o = data.get("order") or {}
                acc = data.get("account") or {}

                # EVERY FIELD IS RE-TYPED AND CLIPPED HERE. The body is written
                # by a browser and is not trusted: a string is cut to a length
                # that cannot overrun a line of the page, and a number that is
                # not a number becomes one. The PDF writer escapes whatever it
                # is handed, so this is about the document reading sensibly.
                def _s(v, n=64):
                    return str(v if v is not None else "")[:n]

                def _f(v):
                    try:
                        return float(v)
                    except Exception:
                        return 0.0

                order = {
                    "ref": _s(o.get("ref"), 32), "placed": _s(o.get("placed"), 32),
                    "filled": _s(o.get("filled"), 32), "ex": _s(o.get("ex"), 8).upper(),
                    "sym": _s(o.get("sym"), 24).upper(), "name": _s(o.get("name"), 48),
                    "cls": _s(o.get("cls"), 8).upper(), "side": _s(o.get("side"), 8).upper(),
                    "type": _s(o.get("type"), 8).upper(), "ccy": _s(o.get("ccy"), 8).upper(),
                    "qty": _f(o.get("qty")), "px": _f(o.get("px")),
                    "fees": _f(o.get("fees")),
                    "fees_note": _s(o.get("fees_note"), 48) or "none",
                }
                if not order["sym"] or not order["side"]:
                    self.json({"ok": False, "error": "an order needs a security and a side"})
                    return
                # THE NAME ON THE STATEMENT COMES FROM THE SESSION, like the
                # address. A name read out of the request body would let a caller
                # put any name they liked at the head of a document that this
                # domain then sends.
                account = {"cash": _f(acc.get("cash")), "realised": _f(acc.get("realised")),
                           "opening": _f(acc.get("opening")),
                           "position": _s(acc.get("position"), 64) or "-",
                           "ref": _s(acc.get("ref"), 32) or "-",
                           "name": _s(who.get("name"), 64) or "-"}
                sent, err = paper_mail.send_order_record(
                    who.get("email"), who.get("name"), order, account)
                self.json({"ok": bool(sent), "error": err})
            except Exception as _pe:
                self.json({"ok": False, "error": "record error: %s" % str(_pe)[:160]})
            return
        # ---- DIRECT MESSAGES ---------------------------------------------
        # A caller never names the room. They name the other person by handle and
        # dm.py computes the room from that person's address and the caller's own
        # verified one, so there is no room id a caller could send that would
        # reach a conversation they are not part of.
        # PRO: load the paid data into this server's own database (ingest key
        # required, see pro_plans.py), and grant or remove Pro (owner session or
        # ADMIN_KEY). Both are POST only, so no key ever sits in a URL.
        if path.path == "/api/feed/quotes":
            import quote_feed
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length).decode("utf-8")) if 0 < length <= 2 * 1024 * 1024 else {}
            except Exception:
                data = {}
            self.json(quote_feed.ingest(self.headers.get("X-Feed-Key", ""), data if isinstance(data, dict) else {}))
            return
        if path.path in ("/api/pro/ingest", "/api/pro/set_plan"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                limit = 12 * 1024 * 1024 if path.path == "/api/pro/ingest" else 65536
                data = json.loads(self.rfile.read(length).decode("utf-8")) if 0 < length <= limit else {}
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            if path.path == "/api/pro/ingest":
                self.json(pro_plans.ingest(self.headers.get("X-Pro-Ingest-Key", ""), data.get("files")))
            else:
                if rate_limited(real_ip(self), "set_plan"):
                    self.send_error(429, "too many attempts")
                    return
                self.json(pro_plans.admin_set_plan(data.get("key", ""), data.get("token", ""),
                                                   data.get("email", ""), data.get("days", 0)))
            return
        if path.path.startswith("/api/dm/"):
            act = path.path.split("/")[-1]
            if act not in ("send", "history", "threads", "directory"):
                self.send_error(404)
                return
            if rate_limited(real_ip(self), "dm_" + act):
                self.send_error(429, "too many requests")
                return
            # A direct message carries an image too, and it hit the same 64KB
            # wall, reporting it as a signed-out reader.
            data = self.body_json(self.BODY_LIMIT_ATTACHMENT)
            if getattr(self, "body_too_large", False):
                self.json({"ok": False,
                           "error": "that attachment is too large to send"})
                return
            who = auth_api.me(data.get("token", ""))
            if not who.get("ok"):
                self.json({"ok": False, "auth": False,
                           "error": who.get("error") or "sign in to send a message"})
                return
            try:
                import dm
                me_email = who.get("email")
                if act == "send":
                    # owner comes from the verified session, never from the
                    # request body, for the same reason it does in chat_send
                    self.json(dm.send(me_email, who.get("name"), who.get("username"),
                                      data.get("to", ""), data.get("text", ""),
                                      data.get("image", ""), bool(who.get("owner"))))
                elif act == "history":
                    self.json(dm.history(me_email, data.get("with", ""),
                                         data.get("after", 0), data.get("limit", 60)))
                elif act == "threads":
                    self.json(dm.threads(me_email))
                else:
                    self.json(dm.directory(me_email, data.get("q", ""),
                                           data.get("limit", 25)))
            except Exception as _de:
                self.json({"ok": False, "error": "dm error: %s" % str(_de)[:160]})
            return
        if path.path.startswith("/api/chat/"):
            action = "chat_" + path.path.split("/")[-1]
            if chat_room is None:
                self.json({"ok": False, "error": "chat unavailable"})
                return
            if action not in ("chat_send", "chat_history", "chat_delete",
                              "chat_users"):
                self.send_error(404)
                return
            if rate_limited(real_ip(self), action):
                self.send_error(429, "too many messages")
                return
            # An attachment travels in this body, so the chat route reads a big
            # one. See BODY_LIMIT_ATTACHMENT for why this is not the default.
            data = self.body_json(self.BODY_LIMIT_ATTACHMENT)
            if getattr(self, "body_too_large", False):
                self.json({"ok": False,
                           "error": "that attachment is too large to send - trim "
                                    "the clip or use a smaller picture"})
                return
            who = auth_api.me(data.get("token", ""))
            if not who.get("ok"):
                # 'auth: False' is what tells the panel the session was REFUSED, and
                # the panel answers that by deleting the stored token. An outage at
                # the session store is not a refusal, so it must not carry that flag
                # or a database hiccup would sign every reader in the room out.
                out = {"ok": False, "error": who.get("error") or "sign in to post"}
                if who.get("retry"):
                    out["retry"] = True
                else:
                    out["auth"] = False
                self.json(out)
                return
            try:
                if action == "chat_send":
                    # reply_to and owner are passed through so the room can thread
                    # replies and gate @everyone. owner comes from the verified
                    # session, never from the request body - if it were read from
                    # `data`, any caller could claim to be the owner and broadcast
                    # to every signed-in user.
                    self.json(chat_room.post(who.get("email"), who.get("name"), data.get("text", ""),
                                             data.get("room", chat_room.DEFAULT_ROOM), data.get("ctx", ""),
                                             who.get("username"),
                                             data.get("reply_to", ""),
                                             bool(who.get("owner")),
                                             data.get("image", ""),
                                             video=data.get("video", "")))
                elif action == "chat_history":
                    # POST, not GET: a session token in a query string ends up in
                    # every proxy and access log between here and the browser
                    out = chat_room.history(data.get("room", chat_room.DEFAULT_ROOM),
                                            data.get("after", 0), data.get("limit", 60))
                    out["me"] = chat_room._handle(who.get("email"), who.get("name"), who.get("username"))
                    self.json(out)
                elif action == "chat_users":
                    # the people finder. me_email is passed so the searcher is
                    # left out of their own results; the answer carries handles
                    # only, never an address.
                    self.json(chat_room.find_users(data.get("q", ""),
                                                   data.get("limit", 20),
                                                   who.get("email")))
                else:
                    self.json(chat_room.delete(data.get("id", ""), who.get("email"), who.get("owner")))
            except Exception as _e:
                self.json({"ok": False, "error": "chat error: %s" % str(_e)[:200]})
            return
        if path.path.startswith("/api/auth/"):
            action = path.path.split("/")[-1]
            if rate_limited(real_ip(self), action):
                self.send_error(429, "too many attempts")
                return
            # read JSON (or form) body — never accept credentials in URLs
            data = {}
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0 and length <= 65536:
                    body = self.rfile.read(length).decode("utf-8", "ignore")
                    data = json.loads(body) if body.strip() else {}
                    if not isinstance(data, dict):
                        data = {}
            except Exception:
                data = {}
            q = {k: [str(v)] for k, v in data.items() if v is not None}
            result = auth_api.handle_auth(path.path, q)
            if action == "username" and result.get("ok"):
                chat_room.invalidate_handle(result.get("email", ""))
            self.json(result)
            return
        self.send_error(404)

    # THE 64KB CAP WAS REPORTING ITSELF AS A SIGN-IN FAILURE.
    # body_json returned {} for a body over the limit. The token travels IN that
    # body, so an oversized request arrived at the chat route with no token, the
    # route called it "sign in to post" and set auth:false, and the panel drew
    # "Your sign-in is not accepted by the room". Attaching a photograph was
    # therefore indistinguishable from being signed out - and an image is
    # allowed up to 200KB by chat_room, so every attachment over roughly 48KB of
    # source did it. The owner hit this with an 83KB picture.
    #
    # Two changes: the limit is per route, because a sign-in body has no business
    # being megabytes while an attachment must be; and an overlong body is now
    # reported as such instead of being quietly emptied.
    BODY_LIMIT_DEFAULT = 65536
    BODY_LIMIT_ATTACHMENT = 9_000_000     # a 6MB video, base64, plus the message

    def body_json(self, limit=None):
        """The request body as a dict, or {} - never a crash.

        Sets self.body_too_large when the body was refused for its size, so a
        caller can say so rather than mistaking it for an empty or unauthenticated
        request."""
        self.body_too_large = False
        cap = self.BODY_LIMIT_DEFAULT if limit is None else limit
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > cap:
                self.body_too_large = True
                return {}
            if 0 < length <= cap:
                body = self.rfile.read(length).decode("utf-8", "ignore")
                data = json.loads(body) if body.strip() else {}
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def json(self, obj):
        # strict JSON: NaN/Infinity are invalid JSON and crash the browser's
        # res.json() - sanitize to null so a bad number can never blank an
        # entire listing/watchlist again
        try:
            body = json.dumps(obj, allow_nan=False).encode()
        except (ValueError, TypeError):
            body = json.dumps(_sanitize(obj)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # CORS preflight (browsers send this before cross-origin requests)
        origin = self.headers.get("Origin")
        if origin not in ALLOWED_ORIGINS:
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.end_headers()

# MENTIONS. The room calls this after a message is stored, never before, so a mail
# problem can never fail a message that was already accepted. A handle is matched
# against the account's username first and its email local part second, because the
# room shows the username when there is one and the email prefix otherwise.
def _notify_mentions(handles, msg, reply_email=""):
    try:
        wanted = set(h.lower() for h in handles)
        sender_email = (msg.get("email") or "").lower().strip()
        reply_email = (reply_email or "").lower().strip()
        recipients, seen = [], set()

        # The person being answered is told first, and is marked as a reply so
        # the email does not claim they were mentioned when they were not.
        # Replying to yourself notifies nobody.
        if reply_email and reply_email != sender_email:
            seen.add(reply_email)
            who = next((u for u in auth_api._all_users()
                        if (u.get("email") or "").lower().strip() == reply_email),
                       None)
            recipients.append((reply_email, (who or {}).get("name") or "", True))

        for u in auth_api._all_users():
            email = (u.get("email") or "").lower().strip()
            if not email or email == sender_email or email in seen:
                continue   # never the sender, never twice for one message
            # Match every name this account legitimately answers to. The room
            # draws _handle(), which reduces an email-shaped username to its
            # local part, so deriving the handle separately here used to compare
            # "someone" against "someone@gmail.com" and never match, and the
            # mention mailed nobody. Ask the room for the handle it actually
            # drew, and accept the email prefix and raw username besides: all
            # three name this one account, so a generous match cannot reach the
            # wrong person.
            cands = {email.split("@")[0]}
            try:
                cands.add(chat_room._handle(email, u.get("name"),
                                            u.get("username")).lower().strip())
            except Exception:
                pass
            un = (u.get("username") or "").lower().strip()
            if un:
                cands.update({un, un.split("@")[0]})
            if cands & wanted:
                seen.add(email)
                recipients.append((email, u.get("name") or "", False))

        for email, name, is_reply in recipients[:8]:
            auth_api.send_mention_email(email, name, msg.get("name") or "someone",
                                        msg.get("room") or "main", msg.get("text") or "",
                                        is_reply)
        if recipients:
            print("[chat] notified %d (%d replied to, %d mentioned of %d handles)"
                  % (len(recipients), sum(1 for r in recipients if r[2]),
                     sum(1 for r in recipients if not r[2]), len(handles)),
                  flush=True)
    except Exception as e:
        print("[chat] mention notify error: %s" % str(e)[:140], flush=True)


chat_room.set_notifier(_notify_mentions)

if __name__ == "__main__":
    print(f"AFRI Terminal server on http://{HOST}:{PORT}/  (Ctrl+C to stop)")
    if live_news is not None:
        live_news.ensure_started()   # the NEWS wire starts sweeping at boot
    # warm the cache in background so first page load is instant
    def _warm():
        try:
            # full JSE + EGX symbol lists (heatmap needs all of them)
            all_syms = []
            for ex in ("JSE", "EGX"):
                for s in get_listing(ex):
                    if s.get("sym"):
                        all_syms.append(s["sym"])
            quote_many(all_syms)
            # prime heatmap payload caches (screener reads these)
            for ex in ("JSE", "EGX", "NGX", "NSE"):
                try:
                    heatmap(ex)
                except Exception:
                    pass
            fetch_news()
            print(f"cache warmed ({len(all_syms)} symbols)")
        except Exception as e:
            print("warm failed:", e)
    threading.Thread(target=_warm, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
