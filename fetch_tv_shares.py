#!/usr/bin/env python3
"""fetch_tv_shares.py - fill share counts the valuation pass cannot find elsewhere.

fill_dated_multiples.py builds a market cap from the board close times a share
count. For some listed stocks (mostly EGX) no share count is on file anywhere:
no filing share file, none on the statement or board row, and no filed EPS to
derive one from. This asks the TradingView scanner (the same endpoint
tv_history.py uses for prices) for total_shares_outstanding for exactly those
stocks, and merges the answers into static_data/tv_fundamentals.json, which
bot/statements.py and fill_dated_multiples.py already read as a share source.

A count is kept only when the scanner's own close agrees with the board's close
within 25 per cent, so a ticker that resolves to a different security on
TradingView cannot put its share count on ours.

Usage: python fetch_tv_shares.py [--dry]
"""
import json, os, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(BASE, "static_data")
TV = os.path.join(SD, "tv_fundamentals.json")
AUDIT = os.path.join(SD, "_valuation_audit.json")
SCANNER = "https://scanner.tradingview.com/global/scan"
PREFIX = {"NSE": "NSEKE", "NGX": "NSENG", "JSE": "JSE", "EGX": "EGX"}
DRY = "--dry" in sys.argv


def scan(symbols):
    body = json.dumps({"symbols": {"tickers": symbols, "query": {"types": []}},
                       "columns": ["total_shares_outstanding", "close", "market_cap_basic", "currency"]}).encode()
    req = urllib.request.Request(SCANNER, data=body, headers={"Content-Type": "application/json",
                                                             "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8")).get("data") or []


def main():
    rows = json.load(open(AUDIT, encoding="utf-8"))["rows"]
    want = {}
    for r in rows:
        why = " ".join(str(v) for v in (r.get("reasons") or {}).values())
        if r.get("price") and ("no market capitalisation" in why or "share count" in why):
            want["%s:%s" % (PREFIX[r["ex"]], r["ticker"])] = r
    print("asking TradingView for %d share counts" % len(want))
    tv = json.load(open(TV, encoding="utf-8")) if os.path.exists(TV) else {}
    got = kept = 0
    syms = list(want)
    for i in range(0, len(syms), 100):
        for d in scan(syms[i:i + 100]):
            sym, vals = d.get("s"), d.get("d") or []
            r = want.get(sym)
            if not r or len(vals) < 2:
                continue
            got += 1
            sh, close = vals[0], vals[1]
            if not (isinstance(sh, (int, float)) and sh > 0 and isinstance(close, (int, float)) and close > 0):
                continue
            px = float(r["price"])
            if r["ex"] == "JSE":
                close = close  # both sides in cents on the JSE
            if not (0.75 <= close / px <= 1.25):
                print("  skipped %s: TradingView close %s vs board %s" % (sym, close, px))
                continue
            for k in {r["sym"], r["ticker"], str(r["sym"]).split(".")[0]}:
                rec = tv.get(k) or {}
                rec["total_shares_outstanding"] = sh
                rec["sharesFetched"] = time.strftime("%Y-%m-%d")
                rec["sharesSource"] = "TradingView scanner total_shares_outstanding (%s)" % sym
                tv[k] = rec
            kept += 1
        time.sleep(1)
    print("TradingView answered %d, %d share counts kept" % (got, kept))
    if not DRY and kept:
        json.dump(tv, open(TV, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
