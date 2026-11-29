#!/usr/bin/env python3
"""fill_dated_multiples.py - compute every market multiple the analytics store withholds.

OWNER, 2026-11-30: "make sure all valuations are there, I dont want to see withheld,
calculate on all". The analytics export and the guards after it withheld P/E, P/B,
P/S, earnings yield and EV/EBIT for ~1,600 securities. The two big reasons were
inputs this pipeline already holds:

  * "the market capitalisation ... carries no price date": the statement file's
    stored cap is undated and the board row carries no cap of its own (true of the
    whole NSE board), so the undated cap was kept and refused.
  * "no market capitalisation is on file": no share count was found to build one.

This pass runs LAST in refresh_all, after every withholding guard, so a refresh
cannot blank the figures again. For each analytics file it builds:

  market cap = the board's DATED close x a share count, in the listing currency,
  converted at the dated fx.json rate into the currency the statements are filed
  in, then P/E, P/S and earnings yield on the newest full-year net profit and
  revenue, P/B on the newest full-year book value, EV/EBIT on the same year's
  EBIT and net debt.

Share count, first that exists: the filing-backed share file, the statement
file's sharesOutstanding, the board row, the TradingView scanner, and last the
filed net profit divided by the filed EPS of the same year.

Every value carries its basis: the close and its date, the share count and its
source, the fx rate and its date, and the period. A value the engine already
built on a dated cap is left as it is. A loss gives a negative P/E, printed as
the arithmetic says. Nothing is filled where an input does not exist at all (no
board close, no earnings on file, or a reporting currency with no rate); those
securities are counted and named in the run output.

Idempotent. Usage: python fill_dated_multiples.py [--dry]
"""
import json, os, sys, time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "bot"))
import statements as S  # noqa: E402

SD = os.path.join(BASE, "static_data")
AN = os.path.join(SD, "analytics")
FIN = os.path.join(SD, "financials")
DRY = "--dry" in sys.argv
KEYS = ("pe", "pb", "ps", "earnings_yield", "ev_ebit")
# currencies fixed to another one by law, so no market rate is needed
PEGS = {("NAD", "ZAR"): 1.0, ("ZAR", "NAD"): 1.0, ("ZAC", "ZAR"): 0.01, ("ZAR", "ZAC"): 100.0}


def num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def load_fx():
    d = json.load(open(os.path.join(SD, "fx.json"), encoding="utf-8"))
    rates, asof = {}, None
    for m in d.get("matrix") or []:
        if not m.get("has_rate"):
            continue
        asof = asof or str(m.get("as_of") or "")[:10]
        for c in m.get("cells") or []:
            r = num(c.get("rate"))
            if r:
                rates[(m["base"], c["to"])] = r
    return rates, asof


FX, FX_ASOF = load_fx()
# reporting currencies fx.json does not carry (AUD, CAD, BWP, RWF, UGX), per 1 USD
try:
    _X = json.load(open(os.path.join(SD, "fx_extra.json"), encoding="utf-8"))
    for _c, _r in (_X.get("rates") or {}).items():
        if num(_r):
            FX[("USD", _c)] = float(_r)
            FX[(_c, "USD")] = 1.0 / float(_r)
    _XSRC = "fx_extra.json %s" % _X.get("asOf")
except Exception:
    _XSRC = None


def fx_rate(frm, to):
    frm, to = str(frm or "").upper(), str(to or "").upper()
    if frm == to:
        return 1.0, None
    if (frm, to) in PEGS:
        return PEGS[(frm, to)], "fixed peg"
    if (frm, to) in FX:
        return FX[(frm, to)], "fx.json %s" % FX_ASOF
    if (frm, "USD") in FX and ("USD", to) in FX:
        return FX[(frm, "USD")] * FX[("USD", to)], "%s via USD" % (
            _XSRC if (_XSRC and ((frm, "USD") not in load_fx()[0] or ("USD", to) not in load_fx()[0])) else "fx.json %s" % FX_ASOF)
    return None, None


def is_fy(lab):
    try:
        return S._period_key(lab)[0] == "FY"
    except Exception:
        return False


def shares_for(t, ent, row, ex, inc, periods):
    v, src, _ = S._shares_from_file(t)
    if v:
        return v, src
    v = num(ent.get("sharesOutstanding"))
    if v and v > 0:
        return float(v), "statement file (sharesOutstanding)"
    for key in ("sharesIssued", "sharesOutstanding"):
        v = num((row or {}).get(key))
        if v and v > 0:
            return float(v), "market_%s.json (%s)" % (ex, key)
    tv = S._load_json(os.path.join(SD, "tv_fundamentals.json")) or {}
    for k in (t, str(t).split(".")[0]):
        v = num((tv.get(k) or {}).get("total_shares_outstanding"))
        if v and v > 0:
            return float(v), "TradingView scanner (total_shares_outstanding)"
    for i, lab in enumerate(periods):
        if not is_fy(lab):
            continue
        n, e = S._pick(inc, "net_profit", i), S._pick(inc, "eps", i)
        if num(n) and num(e) and n / e > 0:
            return float(n) / float(e), "filed net profit / filed EPS, %s" % lab
    return None, None


def compute(t):
    doc = S.load_public(t)
    if not doc:
        return None, "no statements on file"
    ent = doc.get("entity") or {}
    secs = doc.get("sections") or {}
    inc, bal = secs.get("income") or {}, secs.get("balance") or {}
    per = doc.get("periods") or []
    ex, row = S.market_record(t)
    if not row:
        return None, "no board close on any exchange file"
    px = num(row.get("price"))
    if px is None:
        px = num(row.get("ltp"))
    if not px or px <= 0:
        return None, "the board row carries no price"
    sess = S.market_session_date(ex, row)
    if not sess:
        return None, "the board close carries no date"
    lcur = str(row.get("currency") or "").strip()
    scale = 100.0 if lcur == "ZAc" else 1.0
    lunit = "ZAR" if lcur == "ZAc" else lcur.upper()
    scur = str(ent.get("currency") or lunit).upper()
    sh, ssrc = shares_for(t, ent, row, ex, inc, per)
    if not sh:
        return None, "no share count and no filed net profit with EPS to derive one"
    rate, rsrc = fx_rate(lunit, scur)
    if rate is None:
        return None, "no %s/%s exchange rate on file" % (lunit, scur)
    cap = px / scale * sh * rate

    # newest full year with a net profit, as the engine's P/E period
    ip = next((i for i, l in enumerate(per) if is_fy(l) and num(S._pick(inc, "net_profit", i)) is not None), None)
    if ip is None:
        ip = next((i for i in range(len(per)) if num(S._pick(inc, "net_profit", i)) is not None), None)
    if ip is None:
        return None, "no net profit on file"
    npf = S._pick(inc, "net_profit", ip)
    rev = S._pick(inc, "revenue", ip)
    ebit = S._pick(inc, "ebit", ip)
    if num(ebit) is None:
        pbt, fin = S._pick(inc, "pbt", ip), S._pick(inc, "net_finance_costs", ip)
        if num(pbt) is not None and num(fin) is not None:
            ebit = pbt + abs(fin)
        else:
            gp, ox = S._pick(inc, "gross_profit", ip), S._pick(inc, "operating_expenses", ip)
            if num(gp) is not None and num(ox) is not None:
                ebit = gp - abs(ox)
    # book value and net debt: the same year when the balance sheet has it, else its newest full year
    ib = ip if num(S._pick(bal, "total_equity", ip)) is not None else next(
        (i for i, l in enumerate(per) if is_fy(l) and num(S._pick(bal, "total_equity", i)) is not None), None)
    te = S._pick(bal, "total_equity", ib) if ib is not None else None
    nd = None
    if ib is not None:
        debt = S._pick(bal, "borrowings", ib)
        if num(debt) is None:
            parts = [abs(x) for x in (S._pick(bal, "borrowings_current", ib),
                                      S._pick(bal, "borrowings_non_current", ib)) if num(x) is not None]
            debt = sum(parts) if parts else None
        cash = S._pick(bal, "cash", ib)
        if num(debt) is not None:
            nd = abs(debt) - (cash if num(cash) is not None else 0.0)
        elif num(cash) is not None:
            nd = -abs(cash)

    v = {}
    if num(npf) and npf != 0:
        v["pe"] = round(cap / npf, 2)
        v["earnings_yield"] = round(npf / cap * 100, 2)
    if num(rev) and rev > 0:
        v["ps"] = round(cap / rev, 2)
    if num(te) and te != 0:
        v["pb"] = round(cap / te, 2)
    if num(ebit) and ebit != 0 and nd is not None:
        v["ev_ebit"] = round((cap + nd) / ebit, 2)
    basis = ("board close %s %s on %s x %s shares (%s)%s" % (
        px, lcur or lunit, sess, "{:,.0f}".format(sh), ssrc,
        "" if rate == 1.0 else ", converted %s->%s at %.6g (%s)" % (lunit, scur, rate, rsrc)))
    return {"values": v, "cap": round(cap), "asOf": sess, "basis": basis,
            "period": per[ip], "bookPeriod": per[ib] if ib is not None else None,
            "currency": scur}, None


def main():
    t0 = time.time()
    filled = kept = 0
    gaps = {}
    names = sorted(f[:-5] for f in os.listdir(AN)
                   if f.endswith(".json") and not f.startswith("_") and "bak" not in f)
    for t in names:
        p = os.path.join(AN, t + ".json")
        if not os.path.exists(os.path.join(FIN, "%s__income.json" % t)):
            continue
        try:
            a = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        val = a.get("valuation") or {}
        missing = [k for k in KEYS if num(val.get(k)) is None]
        if not missing:
            kept += 1
            continue
        res, why = compute(t)
        if not res:
            gaps.setdefault(why, []).append(t)
            continue
        changed = False
        for k in missing:
            if k in res["values"]:
                val[k] = res["values"][k]
                val.pop(k + "_withheld", None)
                val.pop(k + "_withheld_reason", None)
                changed = True
        if not changed:
            gaps.setdefault("no earnings, revenue or book value on file for the multiples", []).append(t)
            continue
        val["marketCap"] = res["cap"]
        val["marketCapPriceAsOf"] = res["asOf"]
        val["marketCapBasis"] = res["basis"]
        val["marketCapSource"] = "fill_dated_multiples.py"
        val["pePeriod"] = val.get("pePeriod") or res["period"]
        val["asOfPeriod"] = val.get("asOfPeriod") or res["period"]
        if res["bookPeriod"]:
            val["pbPeriod"] = res["bookPeriod"]
        val["filledBy"] = "fill_dated_multiples.py %s" % time.strftime("%Y-%m-%d")
        a["valuation"] = val
        a.pop("valuationLabelsCleared", None)
        # the one file that carried withheld rows on its ratio list
        if isinstance(a.get("ratios"), list):
            a["ratios"] = [r for r in a["ratios"]
                           if not str((r or {}).get("key", "")).endswith("_withheld_row")]
        if not DRY:
            json.dump(a, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        filled += 1
    print("fill_dated_multiples: %d filled, %d already complete, %.0fs%s"
          % (filled, kept, time.time() - t0, " (dry run)" if DRY else ""))
    for why, ts in sorted(gaps.items(), key=lambda kv: -len(kv[1])):
        print("  not computable (%d): %s - e.g. %s" % (len(ts), why, ", ".join(ts[:8])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
