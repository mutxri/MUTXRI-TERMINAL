#!/usr/bin/env python3
"""audit_valuations.py - which listed securities still show a missing valuation.

Walks every row of static_data/market_<EX>.json for NSE, NGX, JSE and EGX, finds
the analytics file the panels read for it (the same key forms they try: the
board sym, the ticker, the sym without its suffix), and reports, per security,
the valuation figures that are empty and why. Writes static_data/_valuation_audit.json
and prints a summary.

Usage: python audit_valuations.py [--list]
"""
import json, os, sys, collections

BASE = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(BASE, "static_data")
AN = os.path.join(SD, "analytics")
FIN = os.path.join(SD, "financials")
MULT = ("pe", "pb", "ps", "earnings_yield", "ev_ebit", "peg")
RATIO_KEYS = ("eps", "revenue_growth", "net_margin", "roe", "roa")


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def keys_for(row, ex):
    out = []
    for k in (row.get("sym"), row.get("ticker"), str(row.get("sym") or "").split(".")[0],
              "%s_%s" % (ex, row.get("ticker"))):
        k = str(k or "").strip().upper()
        if k and k not in out:
            out.append(k)
    return out


def main():
    rows_out = []
    summary = collections.Counter()
    by_ex = collections.defaultdict(collections.Counter)
    for ex in ("NSE", "NGX", "JSE", "EGX"):
        m = json.load(open(os.path.join(SD, "market_%s.json" % ex), encoding="utf-8"))
        for r in m.get("stocks") or []:
            ks = keys_for(r, ex)
            akey = next((k for k in ks if os.path.exists(os.path.join(AN, k + ".json"))), None)
            fkey = next((k for k in ks if os.path.exists(os.path.join(FIN, k + "__income.json"))), None)
            rec = {"ex": ex, "sym": r.get("sym"), "ticker": r.get("ticker"), "name": r.get("name"),
                   "instrument": r.get("instrument"), "price": r.get("price"), "analytics": akey,
                   "statements": fkey, "missing": [], "reasons": {}}
            if not akey:
                rec["missing"] = list(MULT) + list(RATIO_KEYS)
                rec["reasons"]["all"] = "no statements on file" if not fkey else "statements on file but no analytics file"
            else:
                a = json.load(open(os.path.join(AN, akey + ".json"), encoding="utf-8"))
                v = a.get("valuation") or {}
                for k in MULT:
                    if not num(v.get(k)):
                        rec["missing"].append(k)
                        rec["reasons"][k] = v.get(k + "_withheld_reason") or v.get("unavailable") or ""
                rat = {x.get("key"): x for x in (a.get("ratios") or []) if isinstance(x, dict)}
                for k in RATIO_KEYS:
                    x = rat.get(k)
                    if x is None or not num(x.get("value")):
                        rec["missing"].append(k)
                        rec["reasons"][k] = (x or {}).get("withheld_reason") or ("no row" if x is None else "")
            st = "complete" if not rec["missing"] else ("nothing" if len(rec["missing"]) >= len(MULT) + len(RATIO_KEYS) else "partial")
            rec["state"] = st
            summary[st] += 1
            by_ex[ex][st] += 1
            rows_out.append(rec)
    json.dump({"rows": rows_out, "summary": dict(summary)}, open(os.path.join(SD, "_valuation_audit.json"), "w",
              encoding="utf-8"), ensure_ascii=False, indent=1)
    print("listed securities:", sum(summary.values()), dict(summary))
    for ex in by_ex:
        print("  %s: %s" % (ex, dict(by_ex[ex])))
    miss = collections.Counter(k for r in rows_out for k in r["missing"])
    print("missing by figure:", dict(miss.most_common()))
    if "--list" in sys.argv:
        for r in rows_out:
            if r["missing"]:
                print(r["ex"], r["ticker"], r["state"], r["missing"], {k: str(v)[:60] for k, v in r["reasons"].items()})


if __name__ == "__main__":
    main()
