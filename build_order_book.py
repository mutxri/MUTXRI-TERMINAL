#!/usr/bin/env python3
"""build_order_book.py - build static_data/book_<EX>.json, the TRADE panel's book.

WHAT THIS FILE IS
  One JSON per exchange describing what that exchange actually publishes about
  resting interest. It is the ONLY source the TRADE panel's order book view
  reads. Nothing in the panel invents a level: if this file has no book for a
  security, the panel says so.

WHAT IS PUBLISHED, PER EXCHANGE (checked 2026-10-12, evidence in the file)
  JSE  ShareData (ProfileData, "Price data source: JSE Ltd") publishes a live
       top of book per security: Best Bid Now with Best Bid Volume, Best Offer
       Now with Best Offer Volume, plus the Last 20 Trades (time, price, VWAP,
       volume) and the day's trades, volume traded and value traded. ONE LEVEL
       ONLY: the best bid and the best offer. No ladder, no per-price depth.
       Time granularity: 15 minutes delayed, intraday.
       URL: https://sharedata.co.za/v2/scripts/Quote.aspx?c=<JSE CODE>
       IMPORTANT: the quantity published with the best bid/offer is the size
       resting at THAT ONE PRICE, so it is shown as a level quantity and never
       spread over other prices.

  NSE  No bid or offer is published anywhere free. The exchange's own daily
       price list and live board carry no bid/offer/ask field at all, and the
       Kenyan vendor myStocks offers its order book ("Bids (Demand) and Asks
       (Supply)") only behind a login: its free page states "Partial
       functionality / Data ... Login or Register for full / real-time access".
       Depth is a licensed feed.

  NGX  No bid or offer is published free. The Daily Official List (Equities)
       PDF carries official open, official close, current market price,
       business done quantity, 52 week high/low, dividend dates, EPS and P/E
       only; the web Equities Price List carries previous close, opening, high,
       low, close, change, trades, volume and value only. Real-time bid/offer
       is sold: NGX's own pages describe a tick by tick FIX feed to its X-Gen
       platform for subscribers.

  EGX  No bid or offer is published free, and none could be reached at all:
       the exchange site's classic pages refuse this client, and the free public
       BFF API the site calls (beta.egx.com.eg/api/bff/egx/<name>) answers with
       an F5 "Request Rejected" for every path tried, including the path a
       previous collector had recorded. Its published market watch pages carry
       the closing price, open, high, low, last, value, volume, trades and
       market cap only. EGX depth is a licensed feed.

  For NSE, NGX and EGX this script still writes a file, because the honest
  answer "this exchange publishes no bid or offer" is itself the sourced result
  and the panel quotes it: the file carries published=false, the reason, the
  pages it was checked against and the date checked, so the empty state is
  specific instead of generic.

HARD RULES
  * never write a bid, an ask, a level or a quantity that a source did not
    publish. A field that is absent from the source is absent from the file.
  * no em dashes or en dashes anywhere in the output (served file).
  * JSE only: one HTTP GET per security, paced, with the page's own "as at"
    label stored next to the numbers it belongs to.

Usage:
  python build_order_book.py                 # top up: fetch only what the file lacks
  python build_order_book.py --fresh         # re-fetch every JSE security
  python build_order_book.py --jse --limit 20  # a small JSE sample, no NSE/NGX/EGX

The default run MERGES: a security already in static_data/book_JSE.json is kept
and only the ones missing from it are fetched. That way a throttled or failed
run can never shrink the file, and a security that could not be fetched is
recorded in "unavailable" instead of being written off as "no book published",
which is a different fact.
"""
import json, os, re, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static_data")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
# THE DATE THIS RUN CHECKED THE SOURCE, not the date someone last edited this
# file. It was a hardcoded "2026-10-12", and it is written straight into the
# output as `checked`, which the TRADE panel prints as "Checked <date>". Any
# re-run therefore stamped fresh prices with the old date and told the reader
# the source had last been looked at weeks before it had. It is today, because
# today is when the fetch below happens.
CHECKED = time.strftime("%Y-%m-%d")

ARGS = sys.argv[1:]
LIMIT = None
if "--limit" in ARGS:
    LIMIT = int(ARGS[ARGS.index("--limit") + 1])
ONLY_JSE = "--jse" in ARGS


def fetch(url, timeout=30, referer=None):
    h = {"User-Agent": UA, "Accept": "text/html,application/json,*/*"}
    if referer:
        h["Referer"] = referer
    req = urllib.request.Request(url, headers=h)
    return urllib.request.urlopen(req, timeout=timeout).read().decode(errors="replace")


def strip_dashes(s):
    return str(s).replace("\u2014", "-").replace("\u2013", "-")


# ---------------------------------------------------------------- JSE (real)
JSE_URL = "https://sharedata.co.za/v2/scripts/Quote.aspx?c=%s"
ID = r'id="LatestIntradayData_%s"[^>]*>(.*?)</span>'


def html_field(h, name):
    m = re.search(ID % name, h, re.S)
    if not m:
        return None
    v = re.sub(r"<[^>]+>", " ", m.group(1))
    v = v.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", v).strip()


def to_num(v):
    if v is None:
        return None
    t = str(v).replace(",", "").replace(" ", "").strip()
    if not t or t in ("-", "\u2013", "\u2014"):
        return None
    try:
        f = float(t)
    except ValueError:
        return None
    return f


def parse_jse_quote(code, h, name_hint=None):
    """What ShareData publishes for one JSE security. Absent stays absent."""
    if "LatestIntradayData_LblBestBidNow" not in h:
        return None                       # an unknown code: the page template only
    bid = to_num(html_field(h, "LblBestBidNow"))
    ask = to_num(html_field(h, "LblBestOfferNow"))
    bidq = to_num(html_field(h, "LblBestBidVolume"))
    askq = to_num(html_field(h, "LblBestOfferVolume"))
    # the last trades table: Time | Price | VWAP | Volume rows. The span that
    # wraps it is never closed in this page, so the window stops at the table.
    trades = []
    i = h.find('id="LatestTrades_LblLatestTrades"')
    if i >= 0:
        seg = h[i:i + 8000]
        j = seg.find("</table>")
        if j > 0:
            seg = seg[:j]
        cells = re.findall(r"<td[^>]*>(.*?)</td>", seg, re.S)
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in cells]
        cells = [c for c in cells if c != ""]
        # the first cell is the column heading; start at the first real print
        start = 0
        while start + 3 < len(cells) and not re.match(r"^\d{1,2}:\d{2}$", cells[start]):
            start += 1
        n = start
        while n + 3 < len(cells) and len(trades) < 20:
            t, p, vw, v = cells[n], cells[n + 1], cells[n + 2], cells[n + 3]
            if not re.match(r"^\d{1,2}:\d{2}$", t):
                break
            n += 4
            trades.append({"time": t, "price": to_num(p), "vwap": to_num(vw), "volume": to_num(v)})
    name = name_hint
    t = re.search(r"<title>(.*?)</title>", h, re.S)
    if not name and t:
        nm = re.sub(r"\s+", " ", t.group(1)).strip()
        nm = re.sub(r"\s+Intraday trading data\s*$", "", nm)
        parts = nm.split(" ", 1)
        if len(parts) == 2 and parts[0].upper() == code.upper():
            name = parts[1]
    as_at = html_field(h, "LblAbbreviatedDay")
    # The page's own as-at sentence ("Prices as at 5:08pm, 15 mins delayed*")
    m2 = re.search(r"Prices as at ([^<]{0,40})", h)
    if m2:
        as_at = re.sub(r"\s+", " ", m2.group(1)).strip()
    out = {
        "sym": code.upper(),
        "name": strip_dashes(name or ""),
        "bid": bid, "bidQty": bidq,
        "ask": ask, "askQty": askq,
        "last": to_num(html_field(h, "lblLastTrade")),
        "tradeTime": html_field(h, "LblTradeTime"),
        "prevClose": to_num(html_field(h, "LblPrevClose")),
        "open": to_num(html_field(h, "LblOpen")),
        "high": to_num(html_field(h, "LblDaysHigh")),
        "low": to_num(html_field(h, "LblDaysLow")),
        "dayTrades": to_num(html_field(h, "LblDaysTrades")),
        # Volume traded is published as the page's own display string ("1.21m",
        # "733 271.00"). It is stored exactly as published and never converted:
        # turning "1.21m" into 1210000 would invent precision the source did not
        # publish. The exact per-session figures come from the archive instead.
        "volumeTradedPublished": strip_dashes(html_field(h, "LblVolume") or ""),
        "valueTraded": strip_dashes(html_field(h, "LblValueTraded") or ""),
        "asAt": strip_dashes(as_at or ""),
        "trades": trades,
    }
    if all(out[k] is None for k in ("bid", "ask", "last")) and not out["volumeTradedPublished"]:
        return None                       # nothing published: do not write a row
    return out


def jse_one(code, name=None, tries=3):
    """One security. Returns (code, record, status).

    status is "book" when a published top of book came back, "nobook" when the
    source answered with its own page and published no bid and no offer for that
    code, and "unavailable" when no usable answer came back at all. The last two
    are NOT the same fact and are never mixed: a throttled or failed fetch must
    not be recorded as "this exchange publishes nothing".
    """
    last = ""
    for k in range(tries):
        try:
            h = fetch(JSE_URL % urllib.parse.quote(code), referer="https://www.sharedata.co.za/")
        except Exception as e:
            last = "%s %s" % (type(e).__name__, str(e)[:50])
            time.sleep(1.5 * (k + 1))
            continue
        if "LatestIntradayData_LblBestBidNow" not in h:
            return code, None, "nobook"          # the page answered, without a book
        try:
            rec = parse_jse_quote(code, h, name)
        except Exception as e:
            last = "parse %s" % str(e)[:50]
            time.sleep(1.0)
            continue
        if rec:
            return code, rec, "book"
        return code, None, "nobook"
    return code, None, "unavailable"


def load_prev():
    """The book file already on disk, so a bad run can never shrink coverage."""
    p = os.path.join(STATIC, "book_JSE.json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("exchange") == "JSE" and isinstance(d.get("books"), dict):
            return d
    except Exception:
        pass
    return None


def build_jse(fresh=False):
    codes, names = [], {}
    p = os.path.join(STATIC, "market_JSE.json")
    with open(p, encoding="utf-8") as f:
        d = json.load(f)
    for r in d.get("stocks", []):
        c = str(r.get("ticker") or "").strip().upper()
        if c and c not in codes:
            codes.append(c)
            names[c] = str(r.get("name") or "")
    if LIMIT:
        codes = codes[:LIMIT]

    prev = None if fresh else load_prev()
    books = dict(prev.get("books", {})) if prev else {}
    shown_nobook = set(prev.get("shownNoBook", [])) if prev else set()
    if fresh:
        shown_nobook = set()
    todo = [c for c in codes if c not in books]
    print("JSE: %d securities, %d already in the file, %d to fetch" % (len(codes), len(books), len(todo)))
    unavailable = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = {ex.submit(jse_one, c, names.get(c)): c for c in todo}
        done = 0
        for f in as_completed(futs):
            code, rec, status = f.result()
            done += 1
            if status == "book" and rec:
                books[code] = rec
                shown_nobook.discard(code)
            elif status == "nobook":
                shown_nobook.add(code)
            else:
                unavailable.append(code)
            if done % 25 == 0:
                print("   %d/%d fetched, %d books" % (done, len(todo), len(books)), flush=True)
            # a slow, polite pace: this is a free public quote page
            time.sleep(0.35)
    carried = sorted(c for c in books if prev and c in prev.get("books", {}))
    print("JSE: %d of %d carry a published top of book" % (len(books), len(codes)))
    print("      %d shown as no book published, %d could not be fetched this run" % (len(shown_nobook), len(unavailable)))
    out = {
        "exchange": "JSE",
        "published": True,
        "asOf": time.strftime("%Y-%m-%d"),
        "granularity": "Top of book only: the best bid and the best offer, one level each, with the quantity resting at that one price. Plus the last trades (time and sales). No further depth levels are published.",
        "timestamp": "Intraday, delayed 15 minutes",
        "source": "ShareData (ProfileData). The page states: Price data source: JSE Ltd.",
        "sourceUrl": "https://sharedata.co.za/v2/scripts/Quote.aspx?c=<JSE CODE>",
        "checked": CHECKED,
        "unit": "ZAR",
        "unitNote": "This source quotes JSE prices in rand (R). Elsewhere in the terminal JSE prices are in cents (ZAc), which is one hundredth of a rand. The book view prints the rand figure with the source's own unit beside it, so the two are never mixed.",
        "note": "The quantity shown with a bid or an offer is the size resting at that single price as the source publishes it. It is not a sum over hidden levels and no other level is published.",
        "count": len(books),
        "shownNoBook": sorted(shown_nobook),
        "unavailable": sorted(unavailable),
        "carriedOver": len(carried),
        "books": books,
    }
    return out


# ------------------------------------------------- NSE / NGX / EGX (no book)
NO_BOOK = {
    "NSE": {
        "reason": "The Nairobi Securities Exchange publishes no bid and no offer in any free file or page that could be found. Its own daily price list and its live board carry no bid, ask or offer field at all. The Kenyan vendor myStocks shows an order book of bids and asks, but only behind a login: its free page says Partial functionality / Data and Login or Register for full / real-time access. Resting orders are therefore not shown here, and none are invented.",
        "evidence": [
            "https://nse.co.ke/daily-pricelist.html (daily price list: no bid or offer field)",
            "https://www.nse.co.ke/share-price/ (live board: no bid or offer field)",
            "https://live.mystocks.co.ke/stock=SCOM (order book module is login gated)",
        ],
        "tradedVolumeIsPublished": True,
    },
    "NGX": {
        "reason": "The Nigerian Exchange Limited publishes no bid and no offer in its free market data. The Daily Official List (Equities) carries the official open, the official close, the current market price, the business done quantity, the 52 week high and low, dividend dates, EPS and P/E, and nothing about resting orders. The web Equities Price List carries previous closing price, opening, high, low, close, change, trades, volume and value. Bid and offer are part of the NGX licensed real time feed, delivered to subscribers.",
        "evidence": [
            "https://doclib.ngxgroup.com/DownloadsContent/Daily%20Official%20List%20-%20Equities%20for%2009-10-2026.pdf (no bid or offer column)",
            "https://ngxgroup.com/exchange/data/equities-price-list/ (no bid or offer column)",
            "https://ngxgroup.com/exchange/data/real-time-data/ (tick by tick feed, subscribers)",
        ],
        "tradedVolumeIsPublished": True,
    },
    "EGX": {
        "reason": "No bid and no offer for EGX securities could be reached in a free source. The exchange site refuses this client outright, and the free public API the site's own pages call (beta.egx.com.eg/api/bff/egx/<name>) answers with an F5 Request Rejected page for every path tried, including the one a previous collector had recorded. The published market watch pages carry the closing price, open, high, low, last price, value, volume, trades and market cap only.",
        "evidence": [
            "https://www.egx.com.eg/en/prices.aspx (market watch: no bid or offer field)",
            "https://beta.egx.com.eg/api/bff/egx/<name> (every path tried answered Request Rejected)",
            "https://query1.finance.yahoo.com/v8/finance/chart/COMI.CA (the source of this site's EGX history: bid and ask are null)",
        ],
        "tradedVolumeIsPublished": True,
    },
}


def no_book_file(ex):
    d = NO_BOOK[ex]
    return {
        "exchange": ex,
        "published": False,
        "asOf": time.strftime("%Y-%m-%d"),
        "granularity": "None. This exchange publishes no bid and no offer in any free source checked.",
        "timestamp": "Not applicable: nothing is published to timestamp.",
        "source": "No source found. See evidence.",
        "sourceUrl": "",
        "checked": CHECKED,
        "reason": d["reason"],
        "evidence": d["evidence"],
        "tradedVolumeIsPublished": d["tradedVolumeIsPublished"],
        "count": 0,
        "books": {},
    }


def write(name, obj):
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
    bad = [c for c in ("\u2013", "\u2014") if c in s]
    if bad:
        raise SystemExit("%s contains a dash we do not serve: %r" % (name, bad))
    p = os.path.join(STATIC, name)
    if os.path.exists(p):
        import shutil
        shutil.copy2(p, p + ".bak_book_" + time.strftime("%Y%m%d_%H%M%S"))
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)
    print("wrote %s (%d bytes, %d books)" % (name, len(s), len(obj.get("books", {}))))


if __name__ == "__main__":
    jse = build_jse(fresh=("--fresh" in ARGS))
    write("book_JSE.json", jse)
    if not ONLY_JSE:
        for ex in ("NSE", "NGX", "EGX"):
            write("book_%s.json" % ex, no_book_file(ex))
