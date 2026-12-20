#!/usr/bin/env python3
"""Reconcile the NSE universe against the exchange's own daily price list.

Why this exists: the NSE leg of stocks.json is built from African Financials,
an aggregator, and an aggregator is not the exchange. On 2026-12-20 three
securities on our board were challenged as inventions - ALP Industrial REIT,
TRIFIC Green USD I-REIT and the Satrix MSCI World Feeder ETF. All three are on
the NSE's own price list, under REAL ESTATE INVESTMENT TRUST and EXCHANGE
TRADED FUNDS, thinly traded. The reconciliation also found the opposite
problem, which nobody had asked about: instruments the exchange prints and we
do not carry at all, one of them an ETF that traded 2.1 million units that day.

The exchange publishes the list as a scan with no text layer, so it is read by
OCR and every figure here should be treated as a lead to confirm, not as a
replacement for the filing. What it is good for is telling you where to look.

Run: python verify_nse_universe.py
"""
import json, sys, os, re, subprocess, tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(ROOT, "static_data")
STATS = "https://www.nse.co.ke/dataservices/market-statistics/"
TESS = os.environ.get("MX_TESSERACT") or r"C:\Program Files\Tesseract-OCR\tesseract.exe"

sys.path.insert(0, ROOT)
import fetch_bonds as fb          # its http_get already handles the NSE's TLS and block pages


def price_list_url():
    """The daily equity price list, found rather than guessed at."""
    html = fb.http_get(STATS)
    for u in re.findall(r'href="([^"]+\.pdf)"', html, re.I):
        if re.search(r"/\d{1,2}-[A-Za-z]{3}-\d{2,4}\.pdf$", u):
            return u
    raise RuntimeError("no daily equity price list is linked on %s" % STATS)


def ocr(url):
    """Page text of the scanned price list."""
    import urllib.request, fitz
    req = urllib.request.Request(url, headers={"User-Agent": fb.UA})
    raw = urllib.request.urlopen(req, context=fb._ssl_ctx(), timeout=90).read()
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        pdf = os.path.join(tmp, "list.pdf")
        open(pdf, "wb").write(raw)
        doc = fitz.open(pdf)
        for i, page in enumerate(doc):
            if len(page.get_text().strip()) > 400:
                out.append(page.get_text())           # a text layer, if one ever appears
                continue
            png = os.path.join(tmp, "p%d.png" % i)
            page.get_pixmap(dpi=300).save(png)
            subprocess.run([TESS, png, png[:-4], "--psm", "6"],
                           check=True, capture_output=True)
            out.append(open(png[:-4] + ".txt", encoding="utf-8", errors="replace").read())
        doc.close()   # Windows will not delete the directory while this is open
    return "\n".join(out)


# OCR renders the KE prefix as k-euro on a good third of the lines, and the
# leading K goes missing altogether on a few. Normalise the shapes that recur,
# then accept any token of ISIN length carrying enough digits: a strict pattern
# silently dropped Crown Paints, CIC, Portland and nine others from the board,
# which then read as securities the exchange does not list.
def _isin_norm(ln):
    return (ln.replace("\u20ac", "E").replace("\u00a3", "E")
              .replace("\u00e9", "e").replace("\u2018", "").replace("\u2019", ""))


ISIN = re.compile(r"\b(?=[A-Za-z0-9]{10,13}\b)(?=(?:[A-Za-z0-9]*\d){7})[A-Za-z0-9]{10,13}\b")
NOISE = re.compile(r"(?i)\b(index|turnover|total deals|books closure|payment date|announced|"
                   r"market capitalization|shares traded|p\.?o\.? box|e-mail|website)\b"
                   r"|[|\]\[]{1,}.*[|\]\[]")   # page 3 is a ruled table OCR renders as pipes


def board(text):
    """One record per instrument the exchange printed."""
    rows = []
    for raw in text.splitlines():
        ln = _isin_norm(" ".join(raw.split()))
        m = ISIN.search(ln)
        if not m or len(ln) < 30 or NOISE.search(ln):
            continue
        name = re.sub(r"^[\d.,\s]+", "", ln[:m.start()]).strip(" .;")
        if len(name) < 4:
            continue
        rows.append({"name": name, "isin": m.group(0),
                     # the exchange marks a dollar instrument in the name itself
                     "currency": "USD" if re.search(r"(?i)\bUSD\b", name) else "KES",
                     "line": ln})
    return rows


# The list is read by OCR, which confuses a handful of shapes every time:
# B.0.C for BOC, Farmily for Family, Ple and Pic for Plc. Matching therefore
# folds those shapes together and then scores a similarity, rather than
# demanding that two strings agree exactly.
_OCR_FOLD = str.maketrans({"0": "o", "1": "l", "5": "s", "8": "b", "6": "g", "2": "z"})
_DROP = re.compile(r"(?i)\b(plc|ple|pic|pl|ltd|limited|co|company|group|holdings|"
                   r"kenya|k|east africa|ea|ord|nav|usd|kes|the|and|of|preference|"
                   r"shares|share|units|unit|rights)\b")


# The exchange writes REIT and ETF; we spell them out. Fold them together, or
# every trust and fund on the board reads as a security nobody can find.
_EXPAND = (
    (r"\b[id][- ]?reit\b", " real estate investment trust "),
    (r"\breit\b", " real estate investment trust "),
    (r"\betf\b", " exchange traded fund "),
    (r"\bgdr\b", " global depository receipt "),
    (r"\bprp\b", " "),
)


def key(s):
    s = (s or "").lower().replace("&", " and ").replace(".", " ")
    for pat, rep in _EXPAND:
        s = re.sub(pat, rep, s)
    s = re.sub(r"\b\d+[.,]?\d*\b", " ", s)       # par values and prices
    s = _DROP.sub(" ", s)
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s.translate(_OCR_FOLD)


def best(k, pool):
    """The closest entry in pool, and how close, 0 to 1."""
    import difflib
    if not k:
        return None, 0.0
    hit, score = None, 0.0
    for other_k, obj in pool:
        if not other_k:
            continue
        r = difflib.SequenceMatcher(None, k, other_k).ratio()
        # a clean containment counts as a strong match: "bockenya" in "bockenyaltd"
        if len(k) >= 6 and (k in other_k or other_k in k):
            r = max(r, 0.93)
        if r > score:
            hit, score = obj, r
    return hit, score


# 0.74, settled by trying it: the exchange writes "E.APortland Cement" where we
# write "East African Portland Cement", which scores 0.78, and a stricter bar
# reported a company we plainly carry as one the exchange does not list.
MATCH = 0.74


def main():
    url = price_list_url()
    print("exchange price list: %s" % url)
    rows = board(ocr(url))
    print("instruments the exchange printed: %d" % len(rows))

    # listing_NSE.json is the snapshot the site ships, which comes back from
    # Mongo and so lags stocks.json until sync_to_mongodb.py has run. Pass
    # --source=stocks to check the file we have just corrected instead, which
    # is what tells you whether a fix worked before it is pushed.
    if "--source=stocks" in sys.argv:
        src = os.path.join(ROOT, "stocks.json")
        ours = (json.load(open(src, encoding="utf-8")).get("stocks") or {}).get("NSE") or []
    else:
        src = os.path.join(SD, "listing_NSE.json")
        ours = json.load(open(src, encoding="utf-8")).get("stocks") or []
    print("our NSE universe                 : %d  (%s)"
          % (len(ours), os.path.basename(src)))
    ok = [(key(r.get("name")), r) for r in ours if key(r.get("name"))]

    missing, wrong_ccy, matched, isins = [], [], set(), {}
    for b in rows:
        r, score = best(key(b["name"]), ok)
        if r is None or score < MATCH:
            missing.append(b)
            continue
        matched.add(id(r))
        b["matched"] = r
        b["score"] = score
        isins[r.get("ticker")] = b["isin"]
        if b["currency"] != (r.get("currency") or ""):
            wrong_ccy.append((r, b))

    extra = [r for r in ours if id(r) not in matched]

    print()
    print("ON THE EXCHANGE'S LIST, ABSENT FROM OUR UNIVERSE: %d" % len(missing))
    for b in missing:
        print("   %-52s %s" % (b["name"][:52], b["isin"]))
    print()
    print("CURRENCY DISAGREES WITH THE EXCHANGE: %d" % len(wrong_ccy))
    for r, b in wrong_ccy:
        print("   %-8s ours %-4s, the exchange prints %-4s  (%s)"
              % (r.get("ticker"), r.get("currency"), b["currency"], b["name"][:40]))
    print()
    print("IN OUR UNIVERSE, NOT MATCHED ON THE LIST: %d" % len(extra))
    for r in extra:
        print("   %-8s %s" % (r.get("ticker"), (r.get("name") or "")[:52]))
    print()
    # Our universe carries no ISIN on any security, so there is no key that can
    # prove a row is the instrument it claims to be. The exchange prints one
    # against every line, so harvest them: this file is the mapping, and it is
    # worth more than the reconciliation it came from.
    out = os.path.join(SD, "nse_isin_from_exchange.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"source": url, "asOf": None, "note":
                   "ISIN per ticker, read by OCR from the NSE's own daily price list. "
                   "Confirm a line against the list before relying on it.",
                   "isin": isins}, fh, ensure_ascii=False, indent=1)
    print("harvested %d ISINs from the exchange -> %s"
          % (len(isins), os.path.relpath(out, ROOT)))
    print()
    print("A name the exchange prints differently, and OCR noise, both show up as")
    print("unmatched. Read every line above as a lead to confirm against the list.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
