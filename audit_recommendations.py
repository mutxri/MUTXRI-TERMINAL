#!/usr/bin/env python3
"""audit_recommendations.py - re-derive every published recommendation from the
raw files, WITHOUT the engine's code, and report every disagreement.

For each rated security in pro_data/valuation it recomputes, independently:
  price      market_<EX>.json close (ZAc / 100), its date, and its currency
  EPS, P/E   the income statement's EPS row and price / EPS
  models     peer P/E, justified P/B, dividend discount and DCF from the
             statements and the record's own stated r and g
  fair value median of the model values; upside; premium/discount
  signal     the published rules replayed from the stored inputs
and it flags facts that make a recommendation unsafe to sell:
  stale      latest fiscal year more than ~2 years behind
  sanity     P/E under 2 or over 80, dividend yield over 20%, ROE over 80%
  mismatch   any recomputed figure more than 0.5% from the published one

Writes pro_data/valuation/audit.json and prints a summary.
"""
import json, os, re, glob, statistics, collections, time

ROOT = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(ROOT, "static_data")
VAL = os.path.join(ROOT, "pro_data", "valuation")
TOL = 0.005
THIS_YEAR = int(time.strftime("%Y"))
LADDER = ["SHORT", "SELL", "HOLD", "ACCUMULATE", "BUY"]
FIN = re.compile(r"bank|insur|financ|invest|asset manag|reit|mortgage", re.I)


def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def rows(p):
    d = load(p) or {}
    return d, {(r.get("label") or "").strip(): r.get("values") or [] for r in d.get("rows", [])}


def fyv(periods, vals):
    out = {}
    for p, v in zip(periods or [], vals or []):
        m = re.match(r"FY(\d{4})$", p or "")
        if m and isinstance(v, (int, float)):
            out[int(m.group(1))] = float(v)
    return out


def near(a, b, tol=TOL):
    if a is None or b is None:
        return a is None and b is None
    if b == 0:
        return abs(a) < 1e-9
    return abs(a / b - 1) <= tol


def fin_file(ex, t, s):
    for c in (t, s.get("sym"), t + ".JO", t + ".CA"):
        if c and os.path.exists(os.path.join(SD, "financials", c + "__income.json")):
            return c
    return None


def main():
    market = {}
    for ex in ("NSE", "NGX", "JSE", "EGX"):
        for s in (load(os.path.join(SD, "market_%s.json" % ex)) or {}).get("stocks", []):
            market[(ex, s.get("ticker") or s.get("sym"))] = s

    recs = []
    for f in glob.glob(os.path.join(VAL, "*_*.json")):
        if os.path.basename(f) in ("index.json", "backtest.json", "input_checks.json", "audit.json"):
            continue
        r = load(f)
        if r and r.get("signal") not in (None, "NOT RATED"):
            recs.append(r)

    # independent peer P/E table: every security with a price and positive EPS
    pes = collections.defaultdict(list)
    for (ex, t), s in market.items():
        fn = fin_file(ex, t, s)
        if not fn:
            continue
        inc, ri = rows(os.path.join(SD, "financials", fn + "__income.json"))
        eps = fyv(inc.get("periods"), ri.get("EPS") or ri.get("Earnings Per Share"))
        px = s.get("price")
        if not eps or not isinstance(px, (int, float)) or px <= 0:
            continue
        px = px / 100 if (s.get("currency") or "").lower() == "zac" else px
        e = eps[max(eps)]
        if e > 0 and 1 < px / e < 60:
            pes[(ex, s.get("sector") or "")].append(px / e)
            pes[(ex, None)].append(px / e)

    report, tally = {}, collections.Counter()
    for r in recs:
        ex, t = r["exchange"], r["ticker"]
        s = market.get((ex, t), {})
        issues = []
        fn = fin_file(ex, t, s)
        inc, ri = rows(os.path.join(SD, "financials", fn + "__income.json"))
        bal, rb = rows(os.path.join(SD, "financials", fn + "__balance.json"))
        cf, rc = rows(os.path.join(SD, "financials", fn + "__cashflow.json"))

        # ---- price
        px = s.get("price")
        px = px / 100 if (s.get("currency") or "").lower() == "zac" else px
        if not near(px, r["price"]["value"]):
            issues.append(("mismatch", "price %s vs published %s" % (px, r["price"]["value"])))
        if s.get("asOf") != r["price"]["as_of"]:
            issues.append(("mismatch", "price date %s vs published %s" % (s.get("asOf"), r["price"]["as_of"])))
        ccy = "ZAR" if (s.get("currency") or "").lower() == "zac" else s.get("currency")
        if inc.get("currency") and ccy and inc["currency"] != ccy:
            issues.append(("unsafe", "statements in %s, price in %s" % (inc["currency"], ccy)))

        # ---- EPS and P/E
        eps = fyv(inc.get("periods"), ri.get("EPS") or ri.get("Earnings Per Share"))
        npf = fyv(inc.get("periods"), ri.get("Net Profit") or ri.get("Total Profit/Loss"))
        sh = inc.get("sharesOutstanding") or bal.get("sharesOutstanding")
        if not sh and eps and npf:
            ys = [y for y in eps if y in npf and eps[y] > 0 and npf[y] > 0]
            sh = npf[max(ys)] / eps[max(ys)] if ys else None
        ly = max(eps) if eps else None
        if ly and eps[ly] > 0:
            pe = px / eps[ly]
            if r.get("pe") is not None and not near(pe, r["pe"], 0.01):
                issues.append(("mismatch", "P/E %.2f vs published %.2f" % (pe, r["pe"])))
            if pe < 2 or pe > 80:
                issues.append(("sanity", "P/E %.1f is outside 2..80" % pe))

        # ---- one-off earnings: net profit above pre-tax or operating profit
        pbt = fyv(inc.get("periods"), ri.get("Profit Before Tax") or ri.get("Profit Before Income Tax"))
        ebt = fyv(inc.get("periods"), ri.get("Operating Profit (EBIT)") or ri.get("Operating Profit"))
        if npf:
            yn = max(npf)
            if npf[yn] > 0 and ((yn in pbt and npf[yn] > pbt[yn] * 1.10)):
                issues.append(("unsafe", "FY%d net profit above pre-tax profit: one-off earnings" % yn))

        # ---- staleness: newest reported year
        hist = (r.get("estimates") or {}).get("history") or []
        fy = int(hist[-1]["period"][2:]) if hist else None
        if fy is not None and fy < THIS_YEAR - 1:
            issues.append(("stale", "latest reported year FY%d is %d years behind %d" % (fy, THIS_YEAR - fy, THIS_YEAR)))

        # ---- models, from the statements and the record's stated r and g
        rr = r["discount_rate"]["pct"] / 100
        g = r["estimates"]["assumptions"]["long_run_growth_pct"] / 100
        gg = min(g, rr - 0.03)
        mine = {}
        # peer P/E
        sec = pes.get((ex, s.get("sector") or ""), [])
        peer = statistics.median(sec) if len(sec) >= 4 else (statistics.median(pes[(ex, None)]) if len(pes[(ex, None)]) >= 8 else None)
        if ly and eps[ly] > 0 and peer and px / eps[ly] <= 60:
            mine["pe"] = eps[ly] * peer
        # justified P/B
        eq = fyv(bal.get("periods"), rb.get("Total Equity") or rb.get("Total equity") or rb.get("Total Shareholders' Funds"))
        ys = [y for y in sorted(eq) if y in npf and eq[y] > 0][-3:]
        if len(ys) >= 2 and sh:
            roe = statistics.median(npf[y] / eq[y] for y in ys)
            if gg < roe <= 0.60:
                mine["pb"] = eq[ys[-1]] / sh * (roe - gg) / (rr - gg)
            if roe > 0.8:
                issues.append(("sanity", "ROE %.0f%% over 80%%" % (roe * 100)))
        # dividend discount
        dv = {}
        for k in rc:
            if re.match(r"(?i)^dividends? paid", k):
                for y, v in fyv(cf.get("periods"), rc[k]).items():
                    dv[y] = max(dv.get(y, 0.0), abs(v))
        paid = [y for y in dv if dv[y] > 0]
        if len(paid) >= 2 and dv and dv[max(dv)] > 0 and sh:
            dps = dv[max(dv)] / sh
            mine["ddm"] = dps * (1 + gg) / (rr - gg)
            if dps / px > 0.20:
                issues.append(("sanity", "dividend yield %.0f%% over 20%%" % (dps / px * 100)))
        # DCF arithmetic with the record's own growth path
        pub = {k: (m.get("value") if m.get("value") is not None else None) for k, m in r["models"].items()}
        if pub.get("dcf") is not None:
            fcf = fyv(cf.get("periods"), rc.get("Free Cash Flow"))
            if not fcf:
                o, c = fyv(cf.get("periods"), rc.get("Operating Cash Flow")), fyv(cf.get("periods"), rc.get("Capital Expenditure"))
                fcf = {y: o[y] + c[y] for y in o if y in c}
            last3 = [fcf[y] for y in sorted(fcf)][-3:]
            if len(last3) >= 2 and sh:
                base = statistics.median(last3)
                path = [x["revenue_growth_pct"] / 100 for x in r["estimates"]["forecast"]] + [g] * 2
                pv, c = 0.0, base
                for i, x in enumerate(path, 1):
                    c *= 1 + x
                    pv += c / (1 + rr) ** i
                pv += c * (1 + gg) / (rr - gg) / (1 + rr) ** 5
                mine["dcf"] = pv / sh
        for k, v in pub.items():
            if v is None:
                continue
            if k not in mine:
                issues.append(("mismatch", "%s published %.4g, audit could not reproduce it" % (k, v)))
            elif not near(mine[k], v, 0.01):
                issues.append(("mismatch", "%s %.4g vs published %.4g" % (k, mine[k], v)))

        # ---- fair value, upside, premium/discount
        used = [v for v in pub.values() if v is not None]
        fair = statistics.median(used)
        if not near(fair, r["fair_value"]):
            issues.append(("mismatch", "fair value %.4g vs published %.4g" % (fair, r["fair_value"])))
        up = fair / px - 1
        if abs(up * 100 - r["upside_pct"]) > 0.2:
            issues.append(("mismatch", "upside %.1f%% vs published %.1f%%" % (up * 100, r["upside_pct"])))
        if (up > 0) != (r["premium_discount"] == "discount"):
            issues.append(("mismatch", "premium/discount label wrong"))

        # ---- replay the signal rules from the stored inputs
        bands = [(0.40, "BUY"), (0.15, "ACCUMULATE"), (-0.15, "HOLD"), (-0.40, "SELL")]
        i = next((LADDER.index(l) for th, l in bands if up >= th), 0)
        tr = r.get("trend") or {}
        if tr.get("tercile") == 0 and i > 0:
            i -= 1
        elif tr.get("tercile") == 2 and i < 4:
            i += 1
        fin = bool(FIN.search(r.get("sector") or ""))
        qg = "unscored" if fin else (r.get("quality") or {}).get("grade")
        if qg == "weak" and i > 0:
            i -= 1
        elif qg == "strong" and i == 0:
            i = 1
        spread = max(used) / min(used)
        if spread > 2.5:
            i = min(max(i, 1), 3)
        sig = LADDER[i]
        nxt = r["estimates"]["forecast"][0]["net_profit"]
        if nxt <= 0 and sig in ("BUY", "ACCUMULATE"):
            sig = "HOLD"
        if abs(up) > 1.0:
            sig = LADDER[min(max(LADDER.index(sig), 1), 3)]
        if sig == "BUY" and r.get("confidence") != "high":
            sig = "ACCUMULATE"
        if sig != r["signal"]:
            issues.append(("mismatch", "signal replays as %s, published %s" % (sig, r["signal"])))

        kinds = sorted(set(k for k, _ in issues))
        for k in kinds:
            tally[k] += 1
        if not issues:
            tally["clean"] += 1
        report["%s_%s" % (ex, t)] = {"signal": r["signal"], "issues": [{"kind": k, "detail": d} for k, d in issues]}

    with open(os.path.join(VAL, "audit.json"), "w", encoding="utf-8") as fh:
        json.dump({"audited": len(recs), "tally": dict(tally), "securities": report,
                   "built": time.strftime("%Y-%m-%d %H:%M")}, fh, ensure_ascii=False, indent=1)
    print("audited %d recommendations: %s" % (len(recs), dict(tally)))
    return report


if __name__ == "__main__":
    main()
