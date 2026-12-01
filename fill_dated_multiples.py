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


def kind_of(lab):
    """A period label with its year taken out: 'H1 2026' -> 'H1', 'FY2025' -> 'FY'."""
    import re
    k = re.sub(r"(19|20)\d\d", "", str(lab or "")).strip().upper()
    return k or "FY"


def _ebit_at(inc, i):
    e = S._pick(inc, "ebit", i)
    if num(e) is not None:
        return e
    pbt, fin = S._pick(inc, "pbt", i), S._pick(inc, "net_finance_costs", i)
    if num(pbt) is not None and num(fin) is not None:
        return pbt + abs(fin)
    gp, ox = S._pick(inc, "gross_profit", i), S._pick(inc, "operating_expenses", i)
    if num(gp) is not None and num(ox) is not None:
        return gp - abs(ox)
    return None


def fill_ratios(t, a, doc):
    """Recompute every ratio row left blank or withheld, from the filed statements.

    Returns the number of rows filled. Each filled row says how it was built.
    Revenue growth compares a period with the same kind of period a year
    earlier (H1 on H1); where the file has no such pair it uses the two newest
    full years. EPS is the full-year net profit over the share count.
    """
    rows = a.get("ratios")
    if not isinstance(rows, list) or not doc:
        return 0
    secs = doc.get("sections") or {}
    inc, bal, cf = secs.get("income") or {}, secs.get("balance") or {}, secs.get("cashflow") or {}
    per = doc.get("periods") or []
    ent = doc.get("entity") or {}
    pos = {str(l): i for i, l in enumerate(per)}
    fy = [i for i, l in enumerate(per) if is_fy(l)]
    sh_cache = []

    def shares():
        if not sh_cache:
            ex, row = S.market_record(t)
            sh_cache.append(shares_for(t, ent, row, ex, inc, per))
        return sh_cache[0]

    def at(sec, key, i):
        v = S._pick(sec, key, i) if i is not None else None
        return v if num(v) is not None else None

    filled = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        if not (r.get("withheld") or r.get("value") is None):
            continue
        k = r.get("key")
        i = pos.get(str(r.get("period")))
        if i is None:
            i = fy[0] if fy else (0 if per else None)
        if i is None:
            continue
        val, basis, plab = None, None, per[i]
        np_, rev = at(inc, "net_profit", i), at(inc, "revenue", i)
        if k == "eps":
            j = i if is_fy(per[i]) else (fy[0] if fy else i)
            sh, src = shares()
            npj = at(inc, "net_profit", j)
            if sh and npj is not None:
                val, plab = npj / sh, per[j]
                basis = "net profit %s / %s shares (%s)" % (per[j], "{:,.0f}".format(sh), src)
        elif k == "revenue_growth":
            ii = i
            j = next((x for x in range(i + 1, len(per)) if kind_of(per[x]) == kind_of(per[i])), None)
            if j is None or at(inc, "revenue", j) is None or at(inc, "revenue", ii) is None:
                ii = fy[0] if len(fy) > 1 else None
                j = fy[1] if len(fy) > 1 else None
            if ii is not None and j is not None:
                a1, a0 = at(inc, "revenue", ii), at(inc, "revenue", j)
                if a1 is not None and a0:
                    val, plab = (a1 / a0 - 1) * 100, per[ii]
                    basis = "revenue %s on %s" % (per[ii], per[j])
        elif k == "net_margin" and np_ is not None and rev:
            val, basis = np_ / rev * 100, "net profit / revenue, %s" % per[i]
        elif k == "gross_margin" and at(inc, "gross_profit", i) is not None and rev:
            val, basis = at(inc, "gross_profit", i) / rev * 100, "gross profit / revenue, %s" % per[i]
        elif k == "ebit_margin" and _ebit_at(inc, i) is not None and rev:
            val, basis = _ebit_at(inc, i) / rev * 100, "EBIT / revenue, %s" % per[i]
        elif k in ("roe", "roa"):
            # the newest period where the profit and the balance-sheet figure are
            # BOTH on file; a balance sheet often stops a period short of the
            # income statement, and the value then says which period it is
            dk = "total_equity" if k == "roe" else "total_assets"
            order = [i] + [x for x in fy if x != i] + [x for x in range(len(per)) if x != i and x not in fy]
            j = next((x for x in order if at(inc, "net_profit", x) is not None and at(bal, dk, x)), None)
            if j is not None:
                q = at(inc, "net_profit", j) / at(bal, dk, j) * 100
                if abs(q) <= 1000:
                    val, plab = q, per[j]
                    basis = "net profit / %s, %s" % ("equity" if k == "roe" else "total assets", per[j])
                else:
                    r["withheld_reason"] = ("the income statement and the balance sheet are filed in "
                                            "different units (%s), so the ratio is not computed" % per[j])
        elif k == "asset_turnover" and rev is not None and at(bal, "total_assets", i):
            val, basis = rev / at(bal, "total_assets", i), "revenue / total assets, %s" % per[i]
        elif k == "current_ratio" and at(bal, "current_assets", i) is not None and at(bal, "current_liabilities", i):
            val = at(bal, "current_assets", i) / at(bal, "current_liabilities", i)
            basis = "current assets / current liabilities, %s" % per[i]
        elif k == "ocf_to_net_profit" and at(cf, "ocf", i) is not None and np_:
            val, basis = at(cf, "ocf", i) / np_, "operating cash flow / net profit, %s" % per[i]
        elif k == "net_profit" and np_ is not None:
            val, basis = np_, "filed net profit, %s" % per[i]
        if val is not None and k in ("net_margin", "gross_margin", "ebit_margin", "revenue_growth") and abs(val) > 1000:
            r["withheld_reason"] = ("the statements are filed in different units (%s), so the ratio "
                                    "is not computed" % plab)
            val = None
        if val is None:
            continue
        # ratios read as multiples keep 4 places (0.9833x); per cent, money and EPS keep 2
        r["value"] = round(val, 4 if k in ("asset_turnover", "current_ratio", "ocf_to_net_profit") else 2)
        r["period"] = plab
        r["basis"] = basis
        for f in ("withheld", "withheld_reason", "reason"):
            r.pop(f, None)
        filled += 1
    return filled


def fill_peg(a, doc_for=None):
    """PEG = P/E over the net profit growth rate on file (per cent a year)."""
    v = a.get("valuation") or {}
    if num(v.get("peg")) is not None or num(v.get("pe")) is None:
        return False
    g = a.get("growth") or {}
    rate = num(g.get("net_profit_cagr"))
    src = "net profit growth %s to %s" % (g.get("from"), g.get("to"))
    if not rate:
        rate = num(g.get("eps_cagr"))
        src = "EPS growth %s to %s" % (g.get("from"), g.get("to"))
    if not rate and doc_for:
        # no growth rate stored: build it from the filed full years, newest and
        # oldest, where both are profits (a rate off a loss is not defined)
        doc = doc_for()
        if doc:
            inc = (doc.get("sections") or {}).get("income") or {}
            per = doc.get("periods") or []
            fy = [(i, per[i]) for i in range(len(per)) if is_fy(per[i]) and num(S._pick(inc, "net_profit", i)) is not None]
            if len(fy) >= 2:
                (i1, l1), (i0, l0) = fy[0], fy[-1]
                n1, n0 = S._pick(inc, "net_profit", i1), S._pick(inc, "net_profit", i0)
                try:
                    yrs = int(str(l1)[-4:]) - int(str(l0)[-4:])
                except ValueError:
                    yrs = len(fy) - 1
                if n1 > 0 and n0 > 0 and yrs > 0:
                    rate = round(((n1 / n0) ** (1.0 / yrs) - 1) * 100, 2)
                    src = "net profit growth %s to %s, from the filed statements" % (l0, l1)
    if not rate:
        return False
    v["peg"] = round(v["pe"] / rate, 2)
    v["pegBasis"] = "P/E %s / %s (%.2f%% a year)" % (v["pe"], src, rate)
    v.pop("peg_withheld", None)
    v.pop("peg_withheld_reason", None)
    a["valuation"] = v
    return True


def _plain(reason):
    """A stored reason in the reader's terms: what is missing, not 'withheld'."""
    import re
    s = re.sub(r"^\s*Withheld:\s*", "", str(reason or ""), flags=re.I)
    s = re.sub(r"\bis itself withheld\b", "is not on file", s, flags=re.I)
    s = re.sub(r"\b(are|is|was|were) withheld\b", r"\1 not computed", s, flags=re.I)
    s = re.sub(r"\bwithheld\b", "not computed", s, flags=re.I)
    s = re.sub(r"\s*A blank is honest;[^.]*\.", "", s)
    return s.strip()


def scrub_reasons(a):
    """Rewrite every reason still on file for a figure that cannot be computed."""
    changed = False
    v = a.get("valuation") or {}
    for k in list(v.keys()):
        if k.endswith("_withheld_reason") and isinstance(v[k], str):
            n = _plain(v[k])
            if k == "peg_withheld_reason" and ("P/E" in n and "not on file" in n or "market capitalisation" in n):
                n = "no positive net profit growth rate on file to divide the P/E by"
            if n != v[k]:
                v[k], changed = n, True
    for r in a.get("ratios") or []:
        if isinstance(r, dict):
            for f in ("withheld_reason", "reason"):
                if isinstance(r.get(f), str):
                    n = _plain(r[f])
                    if n != r[f]:
                        r[f], changed = n, True
    return changed


def main():
    t0 = time.time()
    filled = kept = rfill = pegs = 0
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
        dirty = False
        val = a.get("valuation") or {}
        missing = [k for k in KEYS if num(val.get(k)) is None]
        if not missing:
            kept += 1
        else:
            res, why = compute(t)
            if not res:
                gaps.setdefault(why, []).append(t)
            else:
                changed = False
                for k in missing:
                    if k in res["values"]:
                        val[k] = res["values"][k]
                        val.pop(k + "_withheld", None)
                        val.pop(k + "_withheld_reason", None)
                        changed = True
                if not changed:
                    gaps.setdefault("no earnings, revenue or book value on file for the multiples", []).append(t)
                else:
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
                    filled += 1
                    dirty = True
        # A ratio the export never wrote is as missing as one it withheld: add the
        # headline rows (EPS, revenue growth, net margin, ROE, ROA) so they are
        # computed below like any other blank row.
        if not isinstance(a.get("ratios"), list):
            a["ratios"] = []
        if isinstance(a.get("ratios"), list):
            have = {r.get("key") for r in a["ratios"] if isinstance(r, dict)}
            cur = a.get("currency") or (S.load_public(t) or {}).get("entity", {}).get("currency") or ""
            for k, lbl, unit in (("eps", "Earnings per share", cur), ("revenue_growth", "Revenue growth", "%"),
                                 ("net_margin", "Net margin", "%"), ("roe", "Return on equity", "%"),
                                 ("roa", "Return on assets", "%")):
                if k not in have:
                    a["ratios"].append({"key": k, "label": lbl, "unit": unit, "value": None, "period": None})
        if isinstance(a.get("ratios"), list):
            n0 = len(a["ratios"])
            if num((a.get("valuation") or {}).get("pe")) is not None:
                a["ratios"] = [r for r in a["ratios"]
                               if not str((r or {}).get("key", "")).endswith("_withheld_row")]
            dirty = dirty or len(a["ratios"]) != n0
            if any(isinstance(r, dict) and (r.get("withheld") or r.get("value") is None) for r in a["ratios"]):
                n = fill_ratios(t, a, S.load_public(t))
                rfill += n
                dirty = dirty or n > 0
        if fill_peg(a, lambda: S.load_public(t)):
            pegs += 1
            dirty = True
        if scrub_reasons(a):
            dirty = True
        if dirty and not DRY:
            json.dump(a, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("fill_dated_multiples: %d multiples filled, %d already complete, %d ratio rows, %d PEGs, %.0fs%s"
          % (filled, kept, rfill, pegs, time.time() - t0, " (dry run)" if DRY else ""))
    for why, ts in sorted(gaps.items(), key=lambda kv: -len(kv[1])):
        print("  not computable (%d): %s - e.g. %s" % (len(ts), why, ", ".join(ts[:8])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
