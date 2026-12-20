#!/usr/bin/env python3
"""Build stocks.json — full listings for JSE, EGX, NGX, NSE.
JSE/EGX: live-capable symbol lists (Yahoo). NGX/NSE: EOD from African Financials.
Run: python build_stocks.py  → writes stocks.json
"""
import difflib, json, re, html, urllib.request, time

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0",
      "Accept-Language": "en-US,en;q=0.9"}

def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

def to_float(s):
    try:
        return float(str(s).replace(",", "").replace("%", "").strip() or 0)
    except ValueError:
        return 0.0

def parse_af_table(page):
    """Parse African Financials share-price table: name, price, chg%, sector, date."""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)
    out = []
    for r in rows:
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S)]
        if len(cells) >= 8 and cells[0] not in ("Company", ""):
            out.append({
                "name": cells[0], "price": to_float(cells[1]), "chgPct": to_float(cells[2]),
                "value": cells[3], "volume": cells[4], "ytd": cells[5],
                "sector": cells[6], "date": cells[7],
            })
    return out

def fetch_twelve(exchange):
    d = json.loads(get(f"https://api.twelvedata.com/stocks?exchange={exchange}"))["data"]
    return d


# ---- the NSE's own register of what is listed --------------------------------
# African Financials is an aggregator, and an aggregator is not the exchange. It
# was missing the Wall Street Africa Banking ETF, which traded 2.1 million units
# on 18 December 2026, and the Dangote Refinery GDR, and it carries every
# Nairobi security as shillings, which is wrong for the two dollar REITs. The
# NSE publishes its own register with a trading symbol and an ISIN against each
# name, so that is read here and used to correct the table rather than to
# replace it: the aggregator still supplies the prices, which the register does
# not carry.
NSE_REGISTER = "https://www.nse.co.ke/listed-companies/"

# The register does not print a currency. The exchange's own daily price list
# does, as a NAV marker against the name: "ALP Industrial REIT NAV USD 1.0431"
# and "TRIFIC Green USD I-REIT NAV USD 1.00" on the list of 18 December 2026.
# TRIFIC carries USD in its name and would be caught anyway; ALP would not, and
# was being published at 1.02 shillings against a net asset value of 1.0431
# dollars. verify_nse_universe.py re-reads that list and will say so if this
# ever stops being true.
NSE_USD = {"ALP", "TRFC"}

# Where the exchange's register and our own curated file disagree on the code
# for the same security. HF Group is HFCK on the register and HFCB here, and
# both carry ISIN KE0000000240, so they are one security under two codes.
# Everything downstream keys on our code and renaming it would orphan the
# financials, so the alias is recorded and the row is matched, not duplicated.
NSE_ALIAS = {"HFCK": "HFCB"}

# Listed, but suspended from trading: the exchange's daily price list of
# 18 December 2026 prints a suspension marker and no volume against each of
# these. They belong in the universe, because they are listed, but not on the
# board as though they were trading.
NSE_SUSPENDED = {"ARM", "MSC", "DCON"}


def _nse_key(name):
    """A name reduced to something two sources can agree on."""
    t = (name or "").lower().replace("&", " and ").replace(".", " ")
    # Strip what describes the wrapper, never expand it. Expanding REIT into
    # "real estate investment trust" made every trust on the board look like
    # every other one: ALP Industrial scored high enough against Laptrust Imara
    # to be treated as the same security, which would have moved a shilling
    # REIT to dollars. What tells two trusts apart is the name in front.
    t = re.sub(r"\b[id][- ]?reit\b|\breit\b|\betf\b|\bgdr\b|\bsukuk\b", " ", t)
    t = re.sub(r"real estate investment trust|exchange traded fund|"
               r"global depository receipts?|feeder|income", " ", t)
    t = re.sub(r"\b\d+[.,]?\d*\b", " ", t)
    t = re.sub(r"(?i)\b(plc|ple|pic|ltd|limited|co|company|group|holdings|kenya|k|"
               r"east africa|ea|ord|nav|usd|kes|the|and|of|aims|issuer|rp)\b", " ", t)
    return re.sub(r"[^a-z]+", "", t)


def nse_register():
    """[{name, ticker, isin}] from the NSE's own listed-companies page.

    Returns [] rather than raising: a rebuild must not fail because the
    exchange's website is down, it just falls back to the pinned list below."""
    try:
        page = get(NSE_REGISTER, timeout=60)
    except Exception as e:
        print("  NSE register unavailable (%s); falling back to the pinned list"
              % str(e)[:60])
        return []
    text = html.unescape(re.sub(r"<[^>]+>", "\n", page))
    lines = [" ".join(l.split()) for l in text.splitlines()]
    lines = [l for l in lines if l]
    out, seen = [], set()
    for i, ln in enumerate(lines):
        m = re.match(r"(?i)^trading symbol\s*:?\s*(.*)$", ln)
        if not m:
            continue
        sym = m.group(1).strip()
        if not sym and i + 1 < len(lines):
            sym = lines[i + 1].strip()          # the register puts it on the next line as often as not
        sym = re.split(r"[\s,/]", sym)[0].upper()
        sym = re.sub(r"\.E\d+$", "", sym)       # SMWF.E0000 is SMWF everywhere else
        if not re.fullmatch(r"[A-Z0-9-]{2,10}", sym or ""):
            continue
        name = ""
        for j in range(i - 1, max(-1, i - 6), -1):
            c = lines[j]
            if re.match(r"(?i)^(isin|trading|listed|sector|symbol)", c) or len(c) < 3:
                continue
            name = c
            break
        isin = ""
        for j in range(i + 1, min(len(lines), i + 5)):
            mi = re.match(r"(?i)^isin\s*code\s*:?\s*([A-Z0-9]{10,14})$", lines[j])
            if mi:
                isin = mi.group(1).upper()
                break
            if re.match(r"(?i)^isin\s*code\s*:?$", lines[j]) and j + 1 < len(lines):
                c = lines[j + 1].strip().upper()
                if re.fullmatch(r"[A-Z0-9]{10,14}", c):
                    isin = c
                    break
        if name and sym not in seen:
            seen.add(sym)
            out.append({"name": name, "ticker": sym, "isin": isin})
    return out


def build():
    stocks = {"JSE": [], "EGX": [], "NGX": [], "NSE": []}

    # ---- JSE (South Africa) — live via Yahoo .JO ----
    print("fetching JSE list…")
    jse = fetch_twelve("XJSE")
    seen = set()
    for x in jse:
        if x.get("type") != "Common Stock": continue
        s = x["symbol"]
        if s in seen: continue
        seen.add(s)
        stocks["JSE"].append({"sym": s + ".JO", "code": s, "name": x["name"],
                              "currency": "ZAc", "country": "South Africa"})
    print(f"  JSE: {len(stocks['JSE'])} common stocks")

    # ---- EGX (Egypt) — live via Yahoo ISIN.CA ----
    print("fetching EGX list…")
    egx = fetch_twelve("XCAI")
    seen = set()

    # Upstream company names that are WRONG for the listed security, usually a
    # foreign company sharing part of the name. Applied at construction because
    # the listing is regenerated from this feed every cycle, so a fix applied to
    # the shipped JSON alone is reverted by the next run.
    EGX_NAME_FIXES = {
        "EGS38161C013": ("Universal for Paper and Packaging Materials (Unipack)", "Paper & Packaging"),
        "EGS38171C012": ("GlaxoSmithKline Egypt S.A.E. (BIOC)", "Pharmaceuticals"),
        "EGS23141C012": ("Creast Mark for Real Estate Investment (CRST)", "Real Estate"),
        "EGS78021C010": ("Egyptian Media Production City (MPRC)", "Real Estate"),
        # EGX Listing Committee 26/08/2026 (effective 31/08/2026): the SPAC renamed
        # from "Hassan Allam Investments & Venture Capital" to Grova Special Purpose
        # Acquisition Company. Source: beta.egx.com.eg/en/news/293979
        "EGS69921C012": ("Grova Special Purpose Acquisition Company", "Financial Services"),
    }

    # CODES THE EXCHANGE RETIRED. HAVC was Hassan Allam Investments & Venture
    # Capital; the EGX Listing Committee of 26/08/2026 approved the name change to
    # Grova Special Purpose Acquisition Company AND the ticker change to GROV.CA,
    # effective from the trading session of 31/08/2026 (EGX news 293979). The
    # upstream feed kept serving HAVC, so the board printed a code the exchange had
    # retired seven weeks earlier and a search for Grova found nothing.
    EGX_CODE_FIXES = {"HAVC": "GROV"}

    def normalize_code(code):
        """Strip a stray market suffix from an upstream symbol.

        The upstream feed sometimes returns ISIN-style codes with a market
        suffix attached ("EGS3E071C013.EGP", "EGS48271C018-EGP"). Appending
        ".CA" to one of those produced a symbol like EGS3E071C013.EGP.CA that
        never matched a price, a logo or a CEO, and split its own price history
        across two filenames. Normalise here so it can never be constructed.
        """
        s = str(code).strip()
        for suffix in (".EGP", "-EGP", ".egp", "-egp"):
            if s.endswith(suffix):
                s = s[: -len(suffix)]
        return s

    for x in egx:
        s = normalize_code(x["symbol"])
        s = EGX_CODE_FIXES.get(s, s)
        if s in seen: continue
        seen.add(s)
        # The upstream feed carries a WRONG company name for some EGX securities,
        # usually a foreign company that shares part of the name: GSK plc for the
        # listed Egyptian entity, "Universal Electronics Inc" for a paper
        # company. The correction must live HERE rather than in the shipped JSON,
        # because the listing is regenerated from this feed every cycle and any
        # fix applied downstream is reverted by the next run.
        nm, sec = EGX_NAME_FIXES.get(s, (x["name"], None))
        row = {"sym": s + ".CA", "code": s, "name": nm,
               "currency": "EGP", "country": "Egypt"}
        if sec: row["sector"] = sec
        stocks["EGX"].append(row)
    print(f"  EGX: {len(stocks['EGX'])} stocks")

    # ---- EGX pinned additions -------------------------------------------------
    # Securities the upstream XCAI feed carries under a form that never reaches
    # the board. The most visible one: Ezz Steel Company S.A.E. (ISIN
    # EGS3C251C013, Reuters ESRS.CA, listed on EGX since 1999, shares outstanding
    # 543,265,027) arrives from the feed as "EGS3C251C013.EGP" and is dropped
    # before the listing is written because it has no Yahoo symbol, so nothing in
    # the EGX history chain can price it. Its statements (ESRS__income/balance/
    # cashflow), its 600x600 logo and its managing director were all collected and
    # were unreachable without a listing row. The row is pinned HERE, where the
    # listing is built, because listing_EGX.json and stocks.json are regenerated
    # every cycle and a fix applied to a shipped file is reverted by the next run.
    # Source: issuer share-information page,
    # https://www.ezzsteel.com/investor-relations/ezz-steel-co-s-a-e/share-information
    EGX_PINNED = [
        {"sym": "EGS3C251C013.CA", "code": "EGS3C251C013", "ticker": "ESRS",
         "short": "ESRS", "name": "Ezz Steel Company S.A.E.", "currency": "EGP",
         "country": "Egypt", "sector": "Basic Materials", "instrument": "common"},
    ]
    _have = {r["sym"] for r in stocks["EGX"]}
    for _row in EGX_PINNED:
        if _row["sym"] not in _have:
            stocks["EGX"].append(dict(_row))
    print(f"  EGX after pinned additions: {len(stocks['EGX'])} stocks")

    # ---- NGX (Nigeria) — EOD from African Financials ----
    print("fetching NGX table…")
    ng = parse_af_table(get("https://africanfinancials.com/nigerian-stock-exchange-share-prices/"))

    # ---- NGX display names and non-session prices -------------------------------
    # The African Financials NGX table returns the CODE in its name column for a
    # number of listings, so the board printed CNIF, MOFI REIF, SFSREIT and ZICHIS
    # where the issuer has a name. Every name below was read off the Nigerian
    # Exchange own company directory
    # (ngxgroup.com/exchange/data/company-profile?symbol=<CODE>), and the pin lives
    # HERE because stocks.json, listing_<EX> and market_<EX> are all regenerated
    # from this feed, so a fix applied to the shipped JSON alone is reverted.
    NGX_NAME_FIXES = {
        "AVAIF": "AVA Infrastructure Fund",
        "CNIF": "Coronation Infrastructure Fund",
        "SFSREIT": "SFS Real Estate Investment Trust",
        "MOFI REIF": "MOFI Real Estate Investment Fund",
        "MOFIREIF": "MOFI Real Estate Investment Fund",
        "CMFC": "Critical Minerals Financing Corp Plc",
        "CONHALLPLC": "Consolidated Hallmark Holdings Plc",
        "HMCALL": "Haldane McCall Plc",
        "IMG": "Industrial & Medical Gases Nigeria Plc",
        "NCR": "NCR (Nigeria) Plc",
        "NEM": "NEM Insurance Plc",
        "NIDF": "Chapel Hill Denham Nig. Infras Debt Fund",
        "OMATEK": "Omatek Ventures Plc",
        "PRESCO": "Presco Plc",
        "SKYAVN": "Skyway Aviation Handling Company Plc",
        "UHOMREIT": "UH Real Estate Investment Trust",
        "UPDC": "UPDC Plc",
        "ZICHIS": "Zichis Agro Allied Industries Plc"
    }

    # A price the daily official list does not carry. AVA Infrastructure Fund shows
    # 1000000.0 with zero volume and zero value; the NGX price list for 18-09-2026
    # has no AVAIF row at all, and the fund directory entry lists 4,075 million
    # units, which would make that print a N4.08 quadrillion valuation. Withheld so
    # the panel shows the honest empty state instead.
    NGX_NO_SESSION_PRICE = {
        "AVAIF": "no print in the official NGX price list for 18-09-2026; the stored 1000000.0 is not a session price"
    }
    for r in ng:
        _code = str(r["name"]).strip().upper()
        _row = {"name": NGX_NAME_FIXES.get(_code, r["name"]), "price": r["price"], "chgPct": r["chgPct"],
                              "value": r["value"], "volume": r["volume"], "ytd": r["ytd"],
                              "sector": r["sector"], "date": r["date"],
                              "currency": "NGN", "country": "Nigeria"}
        if _code in NGX_NO_SESSION_PRICE:
            _row["price"] = None
            _row["priceNote"] = NGX_NO_SESSION_PRICE[_code]
        stocks["NGX"].append(_row)
    print(f"  NGX: {len(stocks['NGX'])} stocks (EOD {ng[0]['date'] if ng else '?'})")

    # ---- NSE (Kenya) — EOD from African Financials ----
    print("fetching NSE table…")
    nse = parse_af_table(get("https://africanfinancials.com/nairobi-securities-exchange-kenya-share-prices/"))
    for r in nse:
        stocks["NSE"].append({"name": r["name"], "price": r["price"], "chgPct": r["chgPct"],
                              "value": r["value"], "volume": r["volume"], "ytd": r["ytd"],
                              "sector": r["sector"], "date": r["date"],
                              "currency": "KES", "country": "Kenya"})
    print(f"  NSE: {len(stocks['NSE'])} stocks (EOD {nse[0]['date'] if nse else '?'})")

    # ---- NSE pinned additions --------------------------------------------------
    # Three securities that trade on the Nairobi board and are priced by the NSE
    # official ticker feed, but that the African Financials table does not carry,
    # so every rebuild of stocks.json and listing_<EX> dropped them out of search
    # and out of the board. Olympia Capital Holdings (OCH) and Uchumi Supermarket
    # (UCHM) are ordinary shares; Satrix MSCI World Feeder (SMWF) is an ETF. The
    # pin lives HERE because stocks.json and listing_NSE.json are regenerated from
    # that table every cycle, and a row added to the shipped JSON alone is reverted
    # by the next run.
    NSE_PINNED = [
        {"sym": "OCH", "ticker": "OCH", "short": "OCH",
         "name": "Olympia Capital Holdings Ltd", "currency": "KES",
         "country": "Kenya", "sector": "Investment", "instrument": "common"},
        {"sym": "UCHM", "ticker": "UCHM", "short": "UCHM",
         "name": "Uchumi Supermarket", "currency": "KES",
         "country": "Kenya", "sector": "Commercial & Services", "instrument": "common"},
        {"sym": "SMWF", "ticker": "SMWF", "short": "SMWF",
         "name": "Satrix MSCI World Feeder ETF", "currency": "KES",
         "country": "Kenya", "sector": "Exchange Traded Funds", "instrument": "structured"},
    ]
    _nse_have = {str(r.get("sym") or r.get("ticker") or r.get("name") or "").upper()
                 for r in stocks["NSE"]}
    for _row in NSE_PINNED:
        if _row["sym"] not in _nse_have:
            stocks["NSE"].append(dict(_row))
    print(f"  NSE after pinned additions: {len(stocks['NSE'])} stocks")

    # ---- reconcile against the exchange's own register -----------------------
    reg = nse_register()
    if reg:
        print(f"  NSE register: {len(reg)} securities, "
              f"{sum(1 for r in reg if r['isin'])} with an ISIN")
        pool = [(_nse_key(r.get("name")), r) for r in stocks["NSE"]]
        added = tagged = fixed = coded = 0
        for official in reg:
            k = _nse_key(official["name"])
            hit, score = None, 0.0
            for ours_k, row in pool:
                if not ours_k or not k:
                    continue
                r = difflib.SequenceMatcher(None, k, ours_k).ratio()
                if len(k) >= 6 and (k in ours_k or ours_k in k):
                    r = max(r, 0.93)
                # the ticker agreeing is worth more than any name similarity
                if (row.get("ticker") or "").upper() == official["ticker"]:
                    r = 1.0
                if r > score:
                    hit, score = row, r
            ccy = "USD" if (official["ticker"] in NSE_USD
                            or re.search(r"(?i)\bUSD\b", official["name"])) else "KES"
            if hit is not None and score >= 0.74:
                # The African Financials table carries a name and no code, so a
                # rebuild used to leave most Nairobi rows with no ticker at all
                # and everything downstream keys on the ticker. The register has
                # the exchange's own trading symbol against each name: take it.
                if not hit.get("ticker"):
                    hit["ticker"] = hit["sym"] = hit["short"] = official["ticker"]
                    coded += 1
                if official["isin"] and not hit.get("isin"):
                    hit["isin"] = official["isin"]
                    tagged += 1
                if hit.get("currency") != ccy:
                    print(f"    {official['ticker']}: currency {hit.get('currency')} -> {ccy} "
                          f"(the exchange's own register)")
                    hit["currency"] = ccy
                    fixed += 1
            else:
                stocks["NSE"].append({
                    "sym": official["ticker"], "ticker": official["ticker"],
                    "short": official["ticker"], "name": official["name"],
                    "isin": official["isin"], "currency": ccy, "country": "Kenya",
                    "sector": "", "instrument":
                        "structured" if re.search(r"(?i)\b(etf|reit|gdr|fund)\b",
                                                  official["name"]) else "common",
                    "price": None, "chgPct": None, "volume": None,
                    "source": "NSE listed-companies register"})
                added += 1
                print(f"    + {official['ticker']}: {official['name'][:52]}")
        print(f"  NSE after the register: {len(stocks['NSE'])} stocks "
              f"({added} added, {coded} given a ticker, {tagged} given an ISIN, "
              f"{fixed} currency corrected)")
    else:
        print("  NSE register not read; the universe is the aggregator's alone")

    meta = {"generated": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
            "note": "JSE/EGX = live via Yahoo chart API. NGX/NSE = end-of-day from African Financials."}
    with open("stocks.json", "w") as f:
        json.dump({"meta": meta, "stocks": stocks}, f, indent=1)
    print("wrote stocks.json")

if __name__ == "__main__":
    build()
