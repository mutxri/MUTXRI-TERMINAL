#!/usr/bin/env python3
"""check_stale_prices.py - board rows whose price stopped while the stock kept trading.

KORRA's board price sat on its 4 October close for two months: Yahoo stopped
serving KORA.CA, every refresh kept the last bar it had, and the board showed
6.85 against an exchange close of 1.88 (a bonus issue had since re-based the
price). An illiquid stock with no trades looks the same on the board, so the
age of a row alone cannot tell the two apart.

This asks the TradingView scanner for the latest close of every JSE and EGX row
older than its board session, and reports the rows where TradingView's close
differs from the board's by more than 5 per cent: those are feed failures, not
quiet stocks. Writes static_data/_stale_price_check.json.

Usage: python check_stale_prices.py
"""
import datetime, json, os, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(BASE, "static_data")
SCANNER = "https://scanner.tradingview.com/global/scan"


def tv_ticker(ex, r):
    if ex == "EGX":
        isin = str(r.get("sym") or "").split(".")[0]
        try:
            m = json.load(open(os.path.join(SD, "_egx_isin_to_ticker.json"), encoding="utf-8"))
            v = m.get(isin)
            if v:
                return "EGX:" + (v.get("ticker") if isinstance(v, dict) else v)
        except Exception:
            pass
        return "EGX:" + str(r.get("ticker"))
    return "JSE:" + str(r.get("ticker"))


def scan(symbols):
    body = json.dumps({"symbols": {"tickers": symbols, "query": {"types": []}},
                       "columns": ["close", "volume", "description"]}).encode()
    req = urllib.request.Request(SCANNER, data=body, headers={"Content-Type": "application/json",
                                                             "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8")).get("data") or []


def main():
    out = []
    for ex in ("EGX", "JSE"):
        m = json.load(open(os.path.join(SD, "market_%s.json" % ex), encoding="utf-8"))
        board = str(m.get("asOf") or "")[:10]
        want = {}
        for r in m.get("stocks") or []:
            a = str(r.get("asOf") or "")[:10]
            if r.get("price") is None or not a or a >= board:
                continue
            want[tv_ticker(ex, r)] = r
        syms = list(want)
        for i in range(0, len(syms), 150):
            for d in scan(syms[i:i + 150]):
                r = want.get(d.get("s"))
                v = d.get("d") or []
                if not r or not v or not isinstance(v[0], (int, float)):
                    continue
                close, px = float(v[0]), float(r["price"])
                if px > 0 and abs(close / px - 1) > 0.05:
                    out.append({"ex": ex, "ticker": r.get("ticker"), "sym": r.get("sym"), "tv": d.get("s"),
                                "boardPrice": px, "boardAsOf": r.get("asOf"), "tvClose": close,
                                "tvVolume": v[1] if len(v) > 1 else None, "ratio": round(close / px, 4)})
        print("%s: %d rows older than the %s session checked" % (ex, len(want), board))
    out.sort(key=lambda x: abs(x["ratio"] - 1), reverse=True)
    json.dump({"checked": datetime.date.today().isoformat(), "rows": out},
              open(os.path.join(SD, "_stale_price_check.json"), "w", encoding="utf-8"), indent=1)
    print("rows where TradingView's close differs from the board by more than 5%%: %d" % len(out))
    for x in out:
        print("  %s %-8s board %s (%s)  TradingView %s  vol %s  x%.3f" % (
            x["ex"], x["ticker"], x["boardPrice"], x["boardAsOf"], x["tvClose"], x["tvVolume"], x["ratio"]))


if __name__ == "__main__":
    main()
