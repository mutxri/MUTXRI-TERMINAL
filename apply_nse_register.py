#!/usr/bin/env python3
"""Correct the NSE leg of stocks.json against the exchange's own register.

stocks.json is curated: it carries cleaned names and a trading code on every
Nairobi row, which build_stocks.py's African Financials table does not, so it
cannot simply be regenerated. But it was also wrong in ways only the exchange
can settle, and it is the file sync_to_mongodb.py pushes to the collection the
hosted backend serves every panel from. So this corrects it in place, from
https://www.nse.co.ke/listed-companies/, and changes nothing else.

What it fixes, found on 2026-12-20:

  ALP Industrial REIT was carried in shillings. The exchange's own daily price
  list prints "NAV USD 1.0431" against a unit price of 1.02, so it is a dollar
  instrument, and a dollar read as a shilling is wrong by about a hundred and
  thirty times. TRIFIC escaped only because USD sits in its name.

  The Wall Street Africa Banking ETF, which traded 2,141,134 units on 18
  December 2026, and the Dangote Refinery GDR were not carried at all. An
  aggregator is not the exchange, and this is what it had missed.

  No Nairobi security carried an ISIN, so nothing could be reconciled by key,
  only by name. The register prints one against every line.

Run: python apply_nse_register.py [--dry-run]
Then: python sync_to_mongodb.py      (to push it to the collection the backend reads)
"""
import difflib, json, os, re, shutil, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import build_stocks as bs          # nse_register() and _nse_key() live there

STOCKS = os.path.join(ROOT, "stocks.json")


def main(dry):
    reg = bs.nse_register()
    if not reg:
        print("the exchange register could not be read; nothing was changed")
        return 1
    print("register: %d securities, %d with an ISIN"
          % (len(reg), sum(1 for r in reg if r["isin"])))

    doc = json.load(open(STOCKS, encoding="utf-8"))
    nse = doc["stocks"]["NSE"]
    print("stocks.json NSE before: %d rows, %d with a ticker, %d with an ISIN"
          % (len(nse), sum(1 for r in nse if r.get("ticker")),
             sum(1 for r in nse if r.get("isin"))))

    by_tick = {}
    for r in nse:
        t = (r.get("ticker") or r.get("sym") or "").upper()
        if t:
            by_tick.setdefault(t, r)
    pool = [(bs._nse_key(r.get("name")), r) for r in nse]

    added, tagged, fixed = [], 0, []
    for o in reg:
        hit = by_tick.get(bs.NSE_ALIAS.get(o["ticker"], o["ticker"]))
        if hit is None:
            k, score = bs._nse_key(o["name"]), 0.0
            for ours_k, row in pool:
                if not ours_k or not k:
                    continue
                s = difflib.SequenceMatcher(None, k, ours_k).ratio()
                if len(k) >= 6 and (k in ours_k or ours_k in k):
                    s = max(s, 0.93)
                if s > score:
                    hit, score = row, s
            if score < 0.74:
                hit = None
        ccy = "USD" if (o["ticker"] in bs.NSE_USD
                        or re.search(r"(?i)\bUSD\b", o["name"])) else "KES"
        if hit is not None:
            if o["isin"] and not hit.get("isin"):
                hit["isin"] = o["isin"]
                tagged += 1
            if (hit.get("currency") or "") != ccy:
                fixed.append((hit.get("ticker"), hit.get("currency"), ccy, o["name"]))
                hit["currency"] = ccy
        else:
            row = {"ticker": o["ticker"], "sym": o["ticker"], "short": o["ticker"],
                   "name": o["name"], "isin": o["isin"], "sector": "",
                   "currency": ccy, "country": "Kenya",
                   "instrument": "structured" if re.search(
                       r"(?i)\b(etf|reit|gdr|fund|trust)\b", o["name"]) else "common",
                   "status": "suspended" if o["ticker"] in bs.NSE_SUSPENDED else "listed",
                   "price": None, "chgPct": None, "volume": None, "value": None,
                   "ytd": None, "date": None,
                   "source": "NSE listed-companies register"}
            nse.append(row)
            added.append(row)

    print()
    print("ADDED, because the exchange lists them and we did not: %d" % len(added))
    for r in added:
        print("   %-6s %-44s %-4s %-10s %s" % (r["ticker"], r["name"][:44], r["currency"],
                                               r["status"], r["isin"]))
    alias = [(k, v) for k, v in bs.NSE_ALIAS.items()]
    if alias:
        print()
        print("THE EXCHANGE CODES THESE DIFFERENTLY FROM US (matched, not duplicated):")
        for k, v in alias:
            print("   register %-6s = ours %-6s" % (k, v))
    print()
    print("CURRENCY CORRECTED: %d" % len(fixed))
    for t, was, now, nm in fixed:
        print("   %-6s %s -> %s   (%s)" % (t, was, now, nm[:46]))
    print()
    print("ISINs attached: %d" % tagged)
    print("stocks.json NSE after: %d rows, %d with a ticker, %d with an ISIN"
          % (len(nse), sum(1 for r in nse if r.get("ticker")),
             sum(1 for r in nse if r.get("isin"))))

    if dry:
        print("\n--dry-run: nothing written")
        return 0
    bak = STOCKS + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
    shutil.copy2(STOCKS, bak)
    with open(STOCKS, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    print("\nwrote stocks.json (previous copy kept at %s)" % os.path.basename(bak))
    print("run sync_to_mongodb.py to push it to the backend's collection")
    return 0


if __name__ == "__main__":
    sys.exit(main("--dry-run" in sys.argv))
