#!/usr/bin/env python3
"""backtest_valuation.py - did the valuation signal predict the next 12 months?

For each formation date the engine (build_valuation.build) values every security
with only what was known then: the close on or before that date and statements
up to the fiscal year before it. Each signal is then compared with the security's
price return over the next HORIZON days, measured against the median return of
its own exchange over the same window (so market moves and currency drop out).

Price returns only: dividends are not added, which understates the return of
high-yield stocks. Shares outstanding are today's count.

Usage: py backtest_valuation.py [YYYY-MM-DD ...]
"""
import json, math, os, statistics, sys
from datetime import datetime, timedelta

import build_valuation as bv

HORIZON = 365
LADDER = ["SHORT", "SELL", "HOLD", "ACCUMULATE", "BUY"]


def spearman(xs, ys):
    def ranks(v):
        o = sorted(range(len(v)), key=lambda i: v[i])
        r = [0] * len(v)
        for k, i in enumerate(o):
            r[i] = k
        return r
    if len(xs) < 5:
        return None
    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def run(as_of):
    end = (datetime.strptime(as_of, "%Y-%m-%d") + timedelta(days=HORIZON)).strftime("%Y-%m-%d")
    recs = bv.build(as_of=as_of, write_out=False, quiet=True)
    rows = []
    for r in recs:
        if r.get("upside_pct") is None:
            continue
        m = bv.load(os.path.join(bv.SD, "market_%s.json" % r["exchange"])) or {}
        s = next((x for x in m.get("stocks", []) if (x.get("ticker") or x.get("sym")) == r["ticker"]), {})
        hp = bv.history_file(r["exchange"], r["ticker"], s)
        c1 = bv.close_on(hp, end) if hp else None
        p0 = r["price"]["quoted"]
        if not c1 or not p0 or (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(c1[0], "%Y-%m-%d")).days > 10:
            continue
        ret = c1[1] / p0 - 1
        if abs(ret) > 5:          # a 500% move in a year is a split or a bad bar
            continue
        models = {k: (v["value"] / r["price"]["value"] - 1) for k, v in r["models"].items() if v.get("value")}
        rows.append({"ex": r["exchange"], "t": r["ticker"], "sig": r["signal"], "up": r["upside_pct"] / 100,
                     "ret": ret, "models": models, "conf": r.get("confidence")})
    med = {}
    for ex in set(x["ex"] for x in rows):
        med[ex] = statistics.median(x["ret"] for x in rows if x["ex"] == ex)
    for x in rows:
        x["xs"] = x["ret"] - med[x["ex"]]
    return rows, end


def report(rows, label):
    print("\n== %s: %d securities with a signal and a forward price" % (label, len(rows)))
    print("  %-11s %5s %10s %10s %8s" % ("signal", "n", "mean xs", "median xs", "beat mkt"))
    summary = {"label": label, "n": len(rows), "signals": {}}
    for s in LADDER[::-1]:
        b = [x["xs"] for x in rows if x["sig"] == s]
        if b:
            beat = 100 * sum(1 for v in b if v > 0) / len(b)
            print("  %-11s %5d %9.1f%% %9.1f%% %7.0f%%" % (s, len(b), 100 * statistics.mean(b),
                  100 * statistics.median(b), beat))
            summary["signals"][s] = {"n": len(b), "median_excess_pct": round(100 * statistics.median(b), 1),
                                     "beat_market_pct": round(beat)}
    ic = spearman([x["up"] for x in rows], [x["xs"] for x in rows])
    summary["rank_corr_upside"] = round(ic, 3) if ic is not None else None
    print("  rank correlation, upside vs excess return: %s" % ("%.3f" % ic if ic is not None else "-"))
    for ex in sorted(set(x["ex"] for x in rows)):
        e = [x for x in rows if x["ex"] == ex]
        ic = spearman([x["up"] for x in e], [x["xs"] for x in e])
        print("    %s n=%d  rank corr %s" % (ex, len(e), "%.3f" % ic if ic is not None else "-"))
    print("  per model (rank corr of that model's own upside vs excess return):")
    for k in ("dcf", "pe", "pb", "ddm", "rim"):
        e = [x for x in rows if k in x["models"]]
        ic = spearman([x["models"][k] for x in e], [x["xs"] for x in e])
        print("    %-4s n=%d  %s" % (k, len(e), "%.3f" % ic if ic is not None else "-"))
    for c in ("high", "medium", "low"):
        e = [x for x in rows if x["conf"] == c]
        ic = spearman([x["up"] for x in e], [x["xs"] for x in e])
        if e:
            print("    confidence %-6s n=%d  rank corr %s" % (c, len(e), "%.3f" % ic if ic is not None else "-"))
    return summary


if __name__ == "__main__":
    dates = sys.argv[1:] or ["2024-06-28", "2025-06-30", "2025-11-27"]
    pooled, windows = [], []
    for d in dates:
        rows, end = run(d)
        report(rows, "%s to %s" % (d, end))
        windows.append([d, end])
        pooled += rows
    summ = report(pooled, "pooled")
    summ.update({"windows": windows, "horizon_days": HORIZON,
                 "method": "Each formation date values every security with only the statements and close "
                           "known then; the signal is compared with the next 12 months of price return "
                           "against the median of its own exchange. Price return only, dividends not added. "
                           "The quality step is left out because past quality scores are not on file.",
                 "built": datetime.now().strftime("%Y-%m-%d %H:%M")})
    os.makedirs(bv.OUT, exist_ok=True)
    with open(os.path.join(bv.OUT, "backtest.json"), "w", encoding="utf-8") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1)
    print("\nwrote", os.path.join(bv.OUT, "backtest.json"))
