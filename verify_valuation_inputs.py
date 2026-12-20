#!/usr/bin/env python3
"""verify_valuation_inputs.py - do the figures behind each signal appear in the
company's own filing?

For every security with a valuation, the newest fiscal year's revenue and net
profit (the two inputs every model leans on) are looked for in that year's
results or annual report on disk. A figure counts as found when it appears in
the document text in any of the scales filings print (units, thousands,
millions, billions), to the precision printed.

Writes pro_data/valuation/input_checks.json: per security, which inputs were
found in which document and page. build_valuation.py reads it so the panel can
say "revenue and net profit checked against <document>, page N".
"""
import json, os, re, glob, collections

# Half-year and quarterly markers as they appear in filenames. A document whose
# own text names its period never reaches this: it is only for the silent ones.
INTERIM_NAME = re.compile(r"(?i)(?:^|[-_ .])(h[12]|q[1-4]|half[-_ ]?year|interim|6m|9m|three[-_ ]months|six[-_ ]months|nine[-_ ]months)(?:[-_ .]|$)")

import build_guidance as bg
import build_valuation as bv

OUT = os.path.join(bv.OUT, "input_checks.json")


def digits_variants(v):
    """The ways a filing may print v: thousands, millions, billions, with the
    usual decimals. Returned as digit-only strings (separators removed)."""
    out = set()
    a = abs(v)
    for div in (1, 1e3, 1e6, 1e9):
        x = a / div
        if x < 10:
            continue
        for dec in (0, 1, 2):
            s = ("%%.%df" % dec) % x
            out.add(s.replace(".", ""))
    return {s for s in out if len(s) >= 3}


NUM = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?: \d{3})+(?:[.,]\d+)?|\d+(?:\.\d+)?)(?![\d])")
TOLERANCE = 0.002     # a stored figure rounded to 0.1 of its printed unit still matches


def page_values(text):
    """Every number printed on the page, as floats. Columns are separate numbers:
    "91,885,019 80,647,429" is two values, not one."""
    vals = []
    # JSE filings separate thousands with thin or non-breaking spaces ("1 556")
    text = re.sub(r"[    ]", " ", text or "")
    for m in NUM.finditer(text):
        s = m.group(1)
        if " " in s:
            s = s.replace(" ", "").replace(",", ".")
        else:
            s = s.replace(",", "")
        try:
            x = float(s)
        except ValueError:
            continue
        if x >= 10:
            vals.append(x)
    return vals


PAGE_WORDS = {
    "revenue": re.compile(r"(?i)revenue|turnover|sales|operating income|total income|interest income|insurance service"),
    "net_profit": re.compile(r"(?i)profit|earnings|net income|attributable|loss for the"),
}


def stored_precision(a):
    """The rounding our own stored figure carries (217,700,000,000 -> 1e8)."""
    p = 1.0
    while p < 1e9 and a and round(a / (p * 10)) * (p * 10) == a:
        p *= 10
    return p


def found_on(text, v, key=None):
    """True when the page prints v at the precision it prints numbers in.

    Audit 2026-11-28: a 0.2% tolerance let coincidences through (Sanlam's net
    profit 15,941m "matched" a policyholder balance of 15 913m). A figure now has
    to agree within half a printed unit, or within the rounding of our own stored
    figure when that is coarser; it needs four or more significant digits; and the
    page has to be about that figure (profit words for profit, revenue words for
    revenue)."""
    if key in PAGE_WORDS and not PAGE_WORDS[key].search(text or ""):
        return False
    a = abs(v)
    sp = stored_precision(a)
    for x in page_values(text):
        if x < 1000:
            continue
        for scale in (1, 1e3, 1e6, 1e9):
            if abs(x * scale - a) <= max(0.5 * scale, 0.5 * sp) and abs(x * scale - a) <= TOLERANCE * a:
                return True
    return False


MIN_TEXT = 1500       # fewer characters than this is a scanned page with no text layer


TESSDATA = os.environ.get("TESSDATA_PREFIX") or r"C:\Program Files\Tesseract-OCR\tessdata"
OCR_MAX_PAGES = 40


def ocr_pages(p):
    """Text of a scanned filing by OCR (Tesseract through PyMuPDF), cached next to
    the plain-text cache. OCR can only fail safe here: a misread digit no longer
    equals the stored figure, so it can leave a figure unfound but never invent a
    match."""
    cp = bg.cache_path(p).replace(".json", ".ocr.json")
    if os.path.exists(cp):
        return bv.load(cp)
    # New OCR is slow (seconds per page); it runs only when asked: VERIFY_OCR=1
    if os.environ.get("VERIFY_OCR") != "1":
        return None
    pages = None
    try:
        import pymupdf
        doc = pymupdf.open(p)
        if len(doc) <= OCR_MAX_PAGES and os.path.isdir(TESSDATA):
            pages = {}
            for i, pg in enumerate(doc, 1):
                tp = pg.get_textpage_ocr(dpi=300, full=True, tessdata=TESSDATA)
                pages[str(i)] = pg.get_text("text", textpage=tp)
        doc.close()
    except Exception as e:
        print("  OCR failed for %s: %s" % (os.path.basename(p), str(e)[:80]))
        pages = None
    with open(cp, "w", encoding="utf-8") as fh:
        json.dump(pages, fh)
    return pages


def readable(p):
    pages = bg.extract(p) or {}
    if sum(len(v or "") for v in pages.values()) >= MIN_TEXT:
        return pages
    pages = ocr_pages(p) or {}
    return pages if sum(len(v or "") for v in pages.values()) >= MIN_TEXT else None


def universe():
    for ex in bv.EXCHANGES:
        m = bv.load(os.path.join(bv.SD, "market_%s.json" % ex)) or {}
        for s in m.get("stocks", []):
            t = s.get("ticker") or s.get("sym")
            for cand in (t, s.get("sym"), t + ".JO", t + ".CA"):
                if cand and os.path.exists(os.path.join(bv.SD, "financials", cand + "__income.json")):
                    yield ex, t, cand
                    break


def main():
    """status per security:
      verified   revenue and net profit both printed in a full-year filing on disk
      mismatch   a readable full-year filing for that year is on disk, but a figure
                 is not in it: the signal is held back until someone checks it
      unchecked  no readable full-year filing on disk (none, interim only, or scanned)
    """
    docs = collections.defaultdict(list)
    names = {}
    corpus = bg.corpus()
    for ex, t, nm, p, y, kind in corpus:
        docs[(ex, t)].append((y, kind, p))
        names[(ex, t)] = nm
    # extract every document that could be a recent filing, on all cores, once
    from concurrent.futures import ProcessPoolExecutor
    todo = sorted({p for ex, t, nm, p, y, kind in corpus
                   if (y is None or y >= bg.THIS_YEAR - 2) and not os.path.exists(bg.cache_path(p))})
    if todo:
        print("extracting %d documents" % len(todo), flush=True)
        with ProcessPoolExecutor(max_workers=max(2, (os.cpu_count() or 4) - 1)) as pool:
            list(pool.map(bg.extract, todo, chunksize=4))
    results, tally = {}, collections.Counter()
    for ex, t, fin in universe():
        st = bv.statements(fin)
        if not st:
            continue
        rev = bv.contiguous(bv.ordered(st["revenue"]))
        npf = dict(bv.ordered(st["net_profit"]))
        if not rev:
            continue
        fy, rv = rev[-1]
        figures = {"revenue": rv, "net_profit": npf.get(fy)}
        cands = []
        for y, kind, p in sorted(docs.get((ex, t), []), key=lambda d: -(d[0] or 0)):
            # a filename year that rules the file out is enough to skip it unread
            if y and y not in (fy, fy + 1) and y < fy:
                continue
            pages = readable(p)
            if not pages or not bg.names_company(pages, names.get((ex, t)), t):
                continue
            # the document's own words decide its period and whether it is a full year
            ty, tk = bg.text_period(pages)
            # Did the document itself say it was a full year, or did we infer that
            # from its file name? The difference matters only for a document from
            # the year AFTER the one being checked: see the guard below.
            sure = False
            if ty and tk in ("annual", "interim"):
                year, annual = ty, tk == "annual"
                sure = True
            elif ty:
                # The document dated itself but only said "period ended". The
                # file name is the remaining evidence: an audited year-end
                # report is not named h1 or half year.
                year = ty
                annual = not INTERIM_NAME.search(os.path.basename(p or ""))
            else:
                # The text said nothing, so fall back to what the file is called.
                # "kind != interim results" alone was too generous: a half year
                # filed under any other kind passed as a full year, and because a
                # June 2026 interim satisfies fy+1 for FY2025 it was then read as
                # the annual report. The full-year profit is of course not printed
                # in a half-year document, so the security was recorded as a
                # mismatch: the panel said the figure was not in the filing, when
                # the truth was that no annual filing had been read at all. That
                # is an accusation against our own data, and it held Crown Paints,
                # Family Bank and Liberty out of the ratings on a false one.
                year = y
                annual = (kind != "interim results"
                          and not INTERIM_NAME.search(os.path.basename(p or "")))
            # A document from the year after the one being checked is accepted only
            # when the document itself says it covers a full year. KCB and NCBA both
            # filed a nine month report whose text said only "period ended" and whose
            # name carries none of the words that mark an interim, so it was read as
            # the FY2025 annual report. The full year profit is not printed in a nine
            # month report, so both banks were published as DIFFERS: the board told a
            # paying reader the figure contradicted the filing when no filing for that
            # year was on disk at all. Not knowing is a different claim from
            # disagreeing, and only one of them is true here.
            if annual and year in (fy, fy + 1):
                cands.append((year, kind, p, pages, sure or year == fy))
        rec = {"fy": "FY%d" % fy, "figures": figures, "revenue": None, "net_profit": None,
               "documents": [os.path.relpath(c[2], bg.ROOT).replace("\\", "/") for c in cands]}
        if not cands:
            rec["status"] = "unchecked"
        else:
            for key, v in figures.items():
                if not v:
                    continue
                for y, kind, p, pages, _sure in cands:
                    pg = next((int(k) for k, text in pages.items() if found_on(text, v, key)), None)
                    if pg:
                        rec[key] = {"document": os.path.relpath(p, bg.ROOT).replace("\\", "/"), "page": pg}
                        break
            if rec["revenue"] and rec["net_profit"]:
                rec["status"] = "verified"
            elif not any(c[4] for c in cands):
                # Every document read was filed in the year AFTER the one being
                # checked and never said for itself that it covered a full year,
                # and neither figure turned up in any of them. The likeliest
                # reading is that this is next year's interim, not this year's
                # annual report: KCB and NCBA each had only a nine month filing on
                # disk, whose text said "period ended" and whose name carries none
                # of the words that mark an interim. Calling that a mismatch told a
                # paying reader the figure contradicted the filing, when no filing
                # for that year had been read at all. Not knowing is a different
                # claim from disagreeing.
                rec["status"] = "unchecked"
                rec["unchecked_why"] = (
                    "the only filing on disk was published the following year and does not "
                    "say that it covers a full year, so it is most likely an interim: this "
                    "figure is unconfirmed rather than contradicted")
            else:
                rec["status"] = "mismatch"
        tally[rec["status"]] += 1
        results["%s_%s" % (ex, t)] = rec
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump({"checks": results, "summary": dict(tally)}, fh, ensure_ascii=False, indent=1)
    print("input checks:", dict(tally))
    return results


if __name__ == "__main__":
    main()
