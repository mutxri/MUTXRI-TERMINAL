#!/usr/bin/env python3
"""build_guidance.py - what each company itself says about the years ahead.

Reads the results announcements and annual reports already on disk (no download),
keeps only FORWARD-LOOKING sentences, and writes them verbatim with the document
and page they came from:

    pro_data/guidance/<EX>_<TICKER>.json

Rules this file keeps:
  * Every statement is a verbatim sentence from the issuer's own document, with
    its file and page. Nothing is paraphrased into a number the issuer did not say.
  * Accounting "expected" language (expected credit losses, useful lives, the
    forward-looking-statements disclaimer...) is not guidance and is dropped.
  * A revenue growth figure is only taken when one sentence ties revenue (or
    turnover/sales) to a growth percentage in the future tense. That figure is
    what build_valuation.py uses for the first forecast year; everything else is
    shown to the reader as the company's words, not fed into the model.
  * Documents older than MAX_AGE_YEARS are history, not guidance, and are skipped.

Text is extracted once with PyMuPDF into a cache outside the repo.
Usage: py build_guidance.py [TICKER ...]
"""
import hashlib, json, os, re, sys, tempfile, time
from concurrent.futures import ProcessPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(ROOT, "static_data")
OUT = os.path.join(ROOT, "pro_data", "guidance")
VERIFIED = os.path.join(ROOT, "pro_data", "guidance_verified")
CACHE = os.environ.get("GUIDANCE_TEXT") or os.path.join(tempfile.gettempdir(), "mutxri_guidance_text")
THIS_YEAR = int(time.strftime("%Y"))
MAX_AGE_YEARS = 2
# From September a statement only about the current year describes a period that
# is nearly over and about to be reported, so it no longer counts as guidance.
LIVE_YEAR = THIS_YEAR + (1 if int(time.strftime("%m")) >= 9 else 0)
MAX_PER_COMPANY = 6

CORPUS = {
    "NSE": ["_nse_pdfs", "_nse_pdf", "static_data/nse_pdfs", "static_data/nse_holders_pdfs", "_dl"],
    "NGX": ["_ngx_pdf", "_web_pdf", "static_data/ngx_pdfs", "static_data/ngx_pdfs_fresh",
            "_ngx_q3", "_ngx_q2_2026", "_ngx_h1_2026"],
    "JSE": ["jse_pdfs", "static_data/jse_pdfs"],
    "EGX": ["static_data/egx_pdfs"],
}
CORPUS_MIXED = ["_gapwork", "_gapwork/pdf", "_dl", "_wk/pdf2"]

FORWARD = re.compile(
    r"\b(outlook|guidance|we expect|we anticipate|(?:is|are|remain|remains) expected to|we project|"
    r"projected to|we forecast|forecast to|we target|targeting|going forward|looking ahead|"
    r"in the (?:coming|next|new|year ahead|medium term)|over the medium term|in the medium term|"
    r"we (?:aim|plan|intend|will continue) to|we are confident|we remain confident|"
    r"for the (?:coming|next|new) (?:financial )?year|for (?:the )?(?:fy|financial year)\s?'?\d{2,4})\b", re.I)
NOT_GUIDANCE = re.compile(
    r"expected credit|expected (?:useful|life|lives|return|volatility|loss|losses|cash ?flows|"
    r"to be (?:settled|recovered|realised|realized|paid|received|utilised|utilized|incurred))|"
    r"forward[- ]looking statements|actuarial|discount rate|ifrs|lease term|impairment|fair value|"
    r"deferred tax|contingent|amortis|depreciat|probability of default|exposure at default|"
    r"\bECL\b|staging|hedge|sensitivity|assumption", re.I)
METRICS = [
    ("revenue", re.compile(r"\b(revenue|turnover|sales|top[- ]line|service revenue|net interest income)\b", re.I)),
    ("ebit", re.compile(r"\b(ebitda|ebit|operating profit|operating income)\b", re.I)),
    ("earnings", re.compile(r"\b(profit|earnings|eps|net income|bottom[- ]line)\b", re.I)),
    ("dividend", re.compile(r"\b(dividend|payout)\b", re.I)),
    ("capex", re.compile(r"\b(capex|capital expenditure|capital investment|invest(?:ment)? of)\b", re.I)),
    ("balance sheet", re.compile(r"\b(loan book|loans and advances|deposits|gearing|leverage|debt)\b", re.I)),
    ("margin", re.compile(r"\b(margin|cost[- ]to[- ]income)\b", re.I)),
    ("volume", re.compile(r"\b(volumes?|production|output|capacity|customers|subscribers)\b", re.I)),
]
NUMBER = re.compile(r"(\d+(?:\.\d+)?\s?(?:%|per ?cent|percent)|(?:KES|KShs?|Kshs?|Ksh|N|₦|NGN|R|ZAR|EGP|USD|US\$|\$)"
                    r"\s?\d[\d,.]*\s?(?:bn|billion|million|m|mn|trillion)?)", re.I)
PAST = re.compile(r"\b(grew|increased|rose|declined|decreased|fell|was up|were up|improved by|recorded|"
                  r"reported|achieved|achieving|delivered|posted|did not|was|were|spent|retains)\b", re.I)
GROWTH = re.compile(r"\b(grow|growth|increase|rise|expand|expansion)\b", re.I)
PCT = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|per ?cent|percent)", re.I)
RANGE = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|per ?cent|percent)?\s?(?:-|to|and)\s?(\d+(?:\.\d+)?)\s?(?:%|per ?cent|percent)", re.I)


# ------------------------------------------------------------------ corpus
def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def boards():
    out = {}
    for ex in CORPUS:
        d = load(os.path.join(SD, "market_%s.json" % ex)) or {}
        out[ex] = d.get("stocks") or []
    return out


def match_ticker(fname, rows):
    """Filename -> (ticker, name). Ticker-named files first (ABGE_2026.pdf,
    ACCESSCORP.pdf), then company-name overlap (Safaricom-PLC-...pdf)."""
    stem = os.path.splitext(os.path.basename(fname))[0]
    bytk = {(r.get("ticker") or r.get("sym") or "").upper(): (r.get("ticker") or r.get("sym"), r.get("name"))
            for r in rows if (r.get("ticker") or r.get("sym"))}
    cands = [stem, stem.split("_")[0], stem.split(".")[0]]
    for c in list(cands):
        if c.upper().endswith("E") and len(c) > 2:
            cands.append(c[:-1])
    for c in cands:
        hit = bytk.get(c.upper())
        if hit:
            return hit
    base = " " + re.sub(r"[^a-z0-9]+", " ", stem.lower()) + " "
    best = None
    for r in rows:
        nm = r.get("name") or ""
        core = re.sub(r"\b(plc|ltd|limited|group|holdings|company|co|kenya|nigeria)\b", "", nm.lower())
        words = [w for w in re.sub(r"[^a-z0-9]+", " ", core).split() if len(w) > 2]
        if not words:
            continue
        hits = sum(1 for w in words if (" %s " % w) in base)
        score = hits / len(words)
        # the issuer's name opens the file name ("Safaricom-PLC-...", "kcb-group-...");
        # a name word buried later ("centum-...-equity-linked-notes") is another issuer
        if base.split()[:3] and words[0] not in base.split()[:3]:
            continue
        if hits >= 1 and score >= 0.6 and (best is None or score > best[0]):
            best = (score, r.get("ticker") or r.get("sym"), nm)
    return (best[1], best[2]) if best else (None, None)


def doc_year(fname):
    ys = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?!\d)", os.path.basename(fname)) if int(y) <= THIS_YEAR]
    return max(ys) if ys else None


def doc_kind(fname):
    f = fname.lower()
    if re.search(r"annual[- _]?report|integrated|_ar\d|afs", f):
        return "annual report"
    if re.search(r"audited|year[- ]ended|fy", f) and "unaudited" not in f:
        return "full-year results"
    if re.search(r"unaudited|interim|half|six[- ]months|h1|q[1-4]|nine|period[- ]ended", f):
        return "interim results"
    return "filing"


SKIP = re.compile(r"notice|resolution|agm|calendar|board|appointment|dividend[- ]announce|"
                  r"announcement-of-an-interim-dividend|circular|prospectus|listing-statement|"
                  r"change|cautionary|book[- ]closure|press-release-review", re.I)


def corpus():
    """[(exchange, ticker, name, path, year, kind)] newest first per ticker; duplicates
    (same file name and size in two folders) are read once."""
    rows = boards()
    seen, out = set(), []
    for ex, dirs in CORPUS.items():
        for d in dirs:
            full = os.path.join(ROOT, d)
            if not os.path.isdir(full):
                continue
            for fn in os.listdir(full):
                if not fn.lower().endswith(".pdf") or SKIP.search(fn):
                    continue
                p = os.path.join(full, fn)
                key = (fn.lower(), os.path.getsize(p))
                if key in seen:
                    continue
                seen.add(key)
                t, nm = match_ticker(fn, rows[ex])
                if not t:
                    continue
                y = doc_year(fn)
                out.append((ex, t, nm, p, y, doc_kind(fn)))
    # Folders holding filings from more than one board: every board's listing is
    # tried, and verify_valuation_inputs.py only counts a file whose text names
    # the company (names_company), so a ticker shared by two boards cannot cross.
    for d in CORPUS_MIXED:
        full = os.path.join(ROOT, d)
        if not os.path.isdir(full):
            continue
        for fn in os.listdir(full):
            if not fn.lower().endswith(".pdf") or SKIP.search(fn):
                continue
            p = os.path.join(full, fn)
            key = (fn.lower(), os.path.getsize(p))
            if key in seen:
                continue
            seen.add(key)
            for ex in CORPUS:
                t, nm = match_ticker(fn, rows[ex])
                if t:
                    out.append((ex, t, nm, p, doc_year(fn), doc_kind(fn)))
    return out


MONTHS = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
PERIOD_END = re.compile(r"(?i)(year|period|twelve months|12 months|52 weeks|53 weeks|six months|half[- ]year|"
                        r"three months|nine months|quarter)\s+ended\s+(?:on\s+)?(?:\d{1,2}(?:st|nd|rd|th)?\s+)?"
                        + MONTHS + r"\s*(?:\d{1,2}(?:st|nd|rd|th)?,?\s*)?(20\d{2})")
INTERIM_WORD = re.compile(r"(?i)six months|half[- ]year|three months|nine months|quarter")
ANNUAL_WORD = re.compile(r"(?i)year|twelve months|12 months|52 weeks|53 weeks")


def text_period(pages):
    """(fiscal year, 'annual' | 'interim') read from the document's own first pages:
    the most common "... ended <date> <year>" phrase. None when it says nothing."""
    head = " ".join((pages or {}).get(str(i), "") or "" for i in range(1, 4))
    head = re.sub(r"\s+", " ", head)
    hits = PERIOD_END.findall(head)
    if not hits:
        return None, None
    years = {}
    for word, y in hits:
        if INTERIM_WORD.search(word):
            k = (int(y), "interim")
        elif ANNUAL_WORD.search(word):
            k = (int(y), "annual")
        else:
            # "period ended" says nothing about length. It was being counted as
            # a full year, which is how half-year filings came back annual: a
            # June interim then satisfied the verifier's year test, the
            # full-year profit was of course not printed in it, and the security
            # was recorded as a mismatch. That reads as "the figure is not in
            # the filing", an accusation against our own data, when nothing had
            # been checked at all.
            k = (int(y), "unclear")
        years[k] = years.get(k, 0) + 1
    # the newest period the document reports on; prior-year columns name older years
    newest = max(y for y, _ in years)
    kinds = [k for (y, k) in years if y == newest]
    # Interim wins outright: an annual report does not describe its own period as
    # a half year, while an interim one routinely quotes full-year comparatives.
    # Only an explicit full-year phrase earns "annual"; "unclear" alone does not,
    # because an unread document is a safer answer than a wrongly read one.
    if "interim" in kinds:
        return newest, "interim"
    if "annual" in kinds:
        return newest, "annual"
    # Only "period ended" was found, which does not say how long the period
    # was. Calling it interim cost 11 securities their verification: a real
    # annual report that happens to say "the period ended 31 December" is a
    # full year. Say so plainly and let the caller, which can see the file
    # name, settle it. Callers that only test == "annual" treat this as not
    # annual, which is the safe reading.
    return newest, "unclear"


# ------------------------------------------------------------------ text
def cache_path(p):
    key = os.path.normcase(os.path.normpath(p))
    h = hashlib.sha1(("%s|%d" % (key, os.path.getsize(p))).encode()).hexdigest()[:16]
    return os.path.join(CACHE, h + ".json")


def extract(p):
    """{page: text} for a PDF, cached. Returns None when the file cannot be read."""
    cp = cache_path(p)
    if os.path.exists(cp):
        return load(cp)
    try:
        import fitz
        doc = fitz.open(p)
        pages = {str(i): pg.get_text("text") for i, pg in enumerate(doc, 1) if i <= 400}
        doc.close()
    except Exception:
        pages = None
    os.makedirs(CACHE, exist_ok=True)
    with open(cp, "w", encoding="utf-8") as f:
        json.dump(pages, f)
    return pages


def sentences(text):
    t = re.sub(r"-\n(?=[a-z])", "", text)
    t = re.sub(r"\s*\n\s*", " ", t)
    t = re.sub(r"\s{2,}", " ", t)
    for s in re.split(r"(?<=[.!?])\s+(?=[A-Z\"“])", t):
        s = s.strip()
        if 40 <= len(s) <= 420:
            yield s


# An outlook section starts at a short heading line naming it. Guidance is only
# read from inside such a section: the same words elsewhere in a report are
# auditor procedure, risk notes, impairment assumptions or market commentary.
HEADING = re.compile(r"^\s*(?:[\d.]+\s*)?(?:group\s+|financial\s+|business\s+|future\s+|strategic\s+)?"
                     r"(outlook|prospects|looking ahead|the year ahead|guidance|future plans|"
                     r"outlook and prospects|prospects and outlook|outlook for (?:the )?(?:year|fy\s?\d{2,4}|20\d{2})|"
                     r"fy\s?\d{2,4} guidance|20\d{2} outlook|20\d{2} guidance)\s*:?\s*$", re.I)
SECTION_CHARS = 3500
# "us" is left out on purpose: it matched "US$" and let macro commentary through.
SUBJECT = re.compile(r"\b(we|our|the group|the company|the bank|the board|management|the business|"
                     r"the directors|the fund|the trust)\b", re.I)
# The future has to be said with a verb: "expectations" or "guidance" alone also
# appear in past-tense results ("achieved our guidance targets").
FUTURE_VERB = re.compile(
    r"\b(will|shall|expects?|expected to|we expect|anticipates?|anticipated to|plans? to|planning to|"
    r"targets?|targeting|aims? to|intends? to|forecasts?|projected to|is projected|looking ahead|"
    r"going forward|in the (?:coming|next|year ahead)|for the (?:coming|next) (?:financial )?year|"
    r"over the medium[- ]term|outlook (?:for|remains)|guidance (?:for|of)|fy\s?'?\d{2}\b.{0,40}(?:expect|target|guid))", re.I)
# Audit round 2: lines that sit inside outlook sections but are not guidance.
NOT_GUIDANCE_AUDIT = re.compile(
    r"\b(thank|thanks|appreciation|appreciate|acknowledg\w*|gratitude|annual general meeting|"
    r"does not recommend|has proposed|have proposed|proposed a final|declared|committee|company secretary|"
    r"performance evaluation|not been reviewed|external auditors?|no assurance|disclaimer|alternative performance|"
    r"\bAPMs?\b|sustainable development goals|\bSDGs?\b|principles applied|exposed to|reputational risk|"
    r"page \d|integrated (?:annual )?report \d{4}|extracts? from)\b", re.I)
HEADER_GLUE = re.compile(r"\(continued\)|chairman.s statement|management overview|\bCEO\s+Chairman\b|"
                         r"\b(?:Aaa|Aa\d|A\d|Baa\d|Ba\d|B\d)\b\s+\S*\.za|"
                         r"\b\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|"
                         r"October|November|December)\s+20\d{2}\s+We\b|sustainability statements|"
                         r"\bSBTi\b|scope 3|safety (?:performance|culture)|fatality", re.I)
STRICT_FUTURE = re.compile(r"\b(will|shall|expects?|expected to|anticipates?|anticipated to|plans? to|"
                           r"(?:is|are|we|board|group|company)\s+targeting|we target|aims? to|intends? to|"
                           r"(?:board|we|group|company)\s+forecasts?|projected to)\b", re.I)
EXTRA_METRICS = [
    ("costs", re.compile(r"\b(costs?|cost base|expenses|opex|AISC)\b", re.I)),
    ("distribution", re.compile(r"\b(distribution|net asset value|NAV|rental income)\b", re.I)),
]
JUNK = re.compile(r"[`|]|\s\d{2}\s\d{2}\s\d{2}\s|\b[A-Z][a-z]?\d?\s[A-Z][a-z]?\d?\s[A-Z][a-z]?\d?\s")
NOT_GUIDANCE_EXTRA = re.compile(
    r"\b(we tested|audit|key audit matter|liquidity risk|scenario|covenant|revenue authority|assessment|"
    r"functional currenc|cash flow forecast|discrete period|terminal growth|going concern|"
    r"probability|stress test|value in use|recoverable amount|tax)\b", re.I)


def clean(s):
    s = s.replace("�", " ").replace(" ", " ").replace("•", " ")
    s = re.sub(r"[-]", " ", s)          # private-use bullet glyphs from PDF fonts
    for lig, plain in ((0xFB01, "fi"), (0xFB02, "fl"), (0xFB00, "ff"), (0xFB03, "ffi")):
        s = s.replace(chr(lig), plain)
    # the terminal serves no em or en dashes; in a quote they become a plain hyphen
    s = s.replace(chr(0x2014), " - ").replace(chr(0x2013), "-")
    s = re.sub(r"\s{2,}", " ", s).strip(" -" + chr(0x2022) + chr(0x00B7))
    return s


def outlook_sections(pages):
    """[(page, text)] for every outlook section: from its heading to the next
    SECTION_CHARS characters, running onto the next page when the section does."""
    keys = sorted((int(k) for k in (pages or {}) if pages[k]), key=int)
    out = []
    for i, pg in enumerate(keys):
        lines = pages[str(pg)].split("\n")
        for j, ln in enumerate(lines):
            if len(ln.strip()) <= 60 and HEADING.match(ln):
                body = "\n".join(lines[j + 1:])
                if len(body) < SECTION_CHARS and i + 1 < len(keys):
                    body += "\n" + pages[str(keys[i + 1])][:SECTION_CHARS - len(body)]
                out.append((pg, body[:SECTION_CHARS]))
    return out


def guidance_in(pages, doc_y):
    found = []
    for pg, text in outlook_sections(pages):
        for s in sentences(text):
            s = clean(s)
            if len(s) < 40:
                continue
            digits = sum(ch.isdigit() for ch in s)
            if digits > 0.25 * len(s) or len(re.findall(r"\b20\d{2}\b", s)) >= 3:
                continue            # a table row or a list of years, not a sentence
            if NOT_GUIDANCE.search(s) or NOT_GUIDANCE_EXTRA.search(s) or NOT_GUIDANCE_AUDIT.search(s) or JUNK.search(s):
                continue
            if not FUTURE_VERB.search(s) or not SUBJECT.search(s):
                continue
            # running headers and footers glue onto sentences in uppercase runs
            if len(re.findall(r"\b[A-Z]{3,}\b", s)) >= 4 or HEADER_GLUE.search(s):
                continue
            # past results that only mention guidance ("we achieved our guidance")
            if PAST.search(s) and not STRICT_FUTURE.search(s):
                continue
            # a sentence about a year already behind the document is history
            yrs = [int(y) for y in re.findall(r"\b(20\d{2})\b", s)]
            yrs += [2000 + int(y) for y in re.findall(r"\bFY\s?'?(\d{2})\b", s, re.I)]
            yrs += [int("20" + a) for a, b in re.findall(r"\b20(\d{2})/(\d{2})\b", s)]
            if yrs and doc_y and max(yrs) < doc_y:
                continue
            # guidance for a year that is already over is no longer guidance
            if yrs and max(yrs) < LIVE_YEAR:
                continue
            if PAST.search(s) and not re.search(r"\b(expect|anticipat|target|project|forecast|guidance|will)\w*", s, re.I):
                continue
            metric = next((m for m, rx in METRICS + EXTRA_METRICS if rx.search(s)), None)
            quant = bool(NUMBER.search(s))
            # A paying reader needs a statement about something measurable; "we will
            # continue to focus on execution" is true of every company and says nothing.
            if not metric and not quant:
                continue
            score = (3 if quant else 1) + (2 if metric in ("revenue", "ebit", "earnings", "dividend") else 1 if metric else 0)
            found.append({"quote": s, "page": int(pg), "metric": metric or "general",
                          "quantitative": quant, "score": score})
    return found


def names_company(pages, name, ticker):
    """True when the document's first pages name the company (or its ticker):
    the check that the file-name match picked the right issuer."""
    head = " ".join((pages or {}).get(str(i), "") for i in range(1, 6)).lower()
    core = re.sub(r"\b(plc|ltd|limited|group|holdings|company|co|kenya|nigeria|south africa)\b", "", (name or "").lower())
    words = [w for w in re.sub(r"[^a-z0-9]+", " ", core).split() if len(w) > 2]
    return bool(words) and words[0] in head or (ticker or "").lower() in re.findall(r"[a-z0-9]+", head)


def revenue_growth(item):
    """Future revenue growth in percent from one sentence, or None."""
    s = item["quote"]
    if item["metric"] != "revenue" or not GROWTH.search(s):
        return None
    if not re.search(r"\b(expect|anticipat|target|project|forecast|guidance|will|aim)\w*", s, re.I):
        return None
    m = RANGE.search(s)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        v = (a + b) / 2
    else:
        ps = [float(x) for x in PCT.findall(s)]
        if len(ps) != 1:
            return None
        v = ps[0]
    return v if -30 <= v <= 60 else None


# ------------------------------------------------------------------ build
def work(job):
    ex, t, nm, p, y, kind = job
    pages = extract(p)
    if not pages or not names_company(pages, nm, t):
        return job, []
    return job, guidance_in(pages, y)


def build(only=None):
    os.makedirs(OUT, exist_ok=True)
    docs = [d for d in corpus() if d[4] and d[4] >= THIS_YEAR - MAX_AGE_YEARS]
    if only:
        docs = [d for d in docs if d[1].upper() in only]
    print("guidance: %d recent documents mapped to listed companies" % len(docs))
    by = {}
    with ProcessPoolExecutor(max_workers=max(2, (os.cpu_count() or 4) - 1)) as pool:
        for i, (job, items) in enumerate(pool.map(work, docs, chunksize=4), 1):
            ex, t, nm, p, y, kind = job
            rel = os.path.relpath(p, ROOT).replace("\\", "/")
            for it in items:
                it.update({"document": rel, "doc_year": y, "kind": kind})
                by.setdefault((ex, t, nm), []).append(it)
            if i % 100 == 0:
                print("  read %d/%d" % (i, len(docs)), flush=True)

    written = 0
    for (ex, t, nm), items in by.items():
        # newest document first, then the strongest statements; one copy of each sentence
        items.sort(key=lambda x: (-(x["doc_year"] or 0), -x["score"]))
        seen, keep = set(), []
        for it in items:
            k = re.sub(r"\W+", "", it["quote"].lower())[-100:]
            if k in seen:
                continue
            seen.add(k)
            keep.append(it)
            if len(keep) >= MAX_PER_COMPANY:
                break
        if not keep:
            continue
        # A growth figure reaches the model ONLY from a hand-confirmed file
        # (pro_data/guidance_verified/<EX>_<T>.json). Automatic reading of numbers
        # was wrong on every case in the first audit (property sales, a national
        # grocery market, an impairment-test assumption), so it is never trusted.
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", t)
        ver = load(os.path.join(VERIFIED, "%s_%s.json" % (ex, safe)))
        rg = None
        if ver and isinstance(ver.get("revenue_growth_pct"), (int, float)) and ver.get("verified_by"):
            rg = (ver["revenue_growth_pct"], {"quote": ver.get("quote"), "document": ver.get("document"),
                                              "page": ver.get("page"), "doc_year": ver.get("doc_year")})
        candidates = [{"pct": revenue_growth(it), "quote": it["quote"], "document": it["document"], "page": it["page"]}
                      for it in keep if revenue_growth(it) is not None]
        lead = keep[0]
        rec = {
            "ticker": t, "exchange": ex, "name": nm, "built": time.strftime("%Y-%m-%d %H:%M"),
            "statement": lead["quote"], "source": lead["document"], "page": lead["page"],
            "date": str(lead["doc_year"]), "kind": lead["kind"],
            "statements": [{k: it[k] for k in ("quote", "page", "document", "doc_year", "kind", "metric", "quantitative")}
                           for it in keep],
            "revenue_growth_pct": rg[0] if rg else None,
            "revenue_growth_basis": (dict(rg[1], verified_by=ver.get("verified_by")) if rg else None),
            "revenue_growth_candidates": candidates,
            "note": "Verbatim sentences from the company's own documents, each with its file and page. "
                    "They are shown as said; the model only uses a company growth figure once a person has "
                    "confirmed it against the document.",
        }
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", t)
        with open(os.path.join(OUT, "%s_%s.json" % (ex, safe)), "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=1)
        written += 1
    print("guidance: wrote %d companies -> %s" % (written, OUT))


if __name__ == "__main__":
    build(set(a.upper() for a in sys.argv[1:]) or None)
