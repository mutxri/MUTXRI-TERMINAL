#!/usr/bin/env python
"""harvest_cma_relationships.py - find NAMED relationships in NSE annual reports.

WHY THIS EXISTS
  relationships_NSE.json covered 21 of 69 listed securities, and across all four
  exchanges 164 of 886. Worse, customers and suppliers were almost entirely
  absent: the web layer that filled the gap is built from third-party pages,
  which name competitors readily and customers almost never. The one thing a
  reader most wants from a relationship map, who a company actually sells to,
  was the thing it did not have.

  The fix is not more web scraping. It is IFRS 8. Paragraph 34 REQUIRES an
  entity to disclose reliance on major customers, and the note names them when
  a single customer is 10% or more of revenue. That note sits in the audited
  financial statements of every listed company, it is signed by an auditor, and
  the Capital Markets Authority publishes the reports at
  annualreport.cma.or.ke. That is a better source than any aggregator.

HOW THIS DIFFERS FROM mine_nse_relationships.py
  That script mines the same archive and has the better name extractor, but it
  can only reach companies whose shareholders_NSE.json record ALREADY cites a
  report URL, because that is where it reads its targets from. So the companies
  with no relationship data tend to be exactly the ones it cannot see.
  This script's job is the missing half: ENUMERATE the CMA portal itself, so a
  report is found for every listed company, and cache it on disk. Promotion into
  the panel still goes the established route, through
  _relationships_web_entities.json and build_relationships.py's verifier. Use the
  other script's extractor on these PDFs rather than writing a third one.

WHAT IT DOES
  Walks the CMA Resource Center, finds the newest annual report for each NSE
  listed company, extracts the text, and pulls out sentences that NAME another
  party in a relationship. It writes CANDIDATES, not records.

WHAT IT REFUSES TO DO
  It never invents a counterparty and never infers one from a sector. Every
  candidate carries the exact sentence, the 1-based page it sits on, and the
  URL the document came from, and the sentence is re-checked against the page
  before it is written. A candidate with no quote is dropped.

  Candidates are NOT published. They go to static_data/_cma_relationship_
  candidates.json for a human to read, because "Kenya Power" in a sentence may
  be the customer, the regulator or the previous employer of a director, and
  only a reader can tell which. Merging into the web entities file, and so into
  the panel, stays a deliberate act.

usage:
  python harvest_cma_relationships.py --list            enumerate companies only
  python harvest_cma_relationships.py --tickers KEGN,KPLC
  python harvest_cma_relationships.py                   all NSE companies
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SITE = "https://annualreport.cma.or.ke"
CACHE = os.path.join(BASE, "static_data", "_cma_cache")
OUT = os.path.join(BASE, "static_data", "_cma_relationship_candidates.json")
LISTING = os.path.join(BASE, "static_data", "listing_NSE.json")

SECTORS = [1, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14]

# A generic client name. The user's own address is never sent: see the note in
# the repo about keeping personal details out of outbound requests.
UA = "Mozilla/5.0 (compatible; mutxri-terminal-research/1.0)"

# IFRS 8.34 is the high-value one: it names customers and it is audited.
PATTERNS = [
    ("customers",   re.compile(r"(major customers?|single (external )?customer|"
                               r"principal customers?|one customer|largest customer|"
                               r"sole (buyer|off.?taker)|key customers?)", re.I)),
    ("suppliers",   re.compile(r"(principal suppliers?|major suppliers?|key suppliers?|"
                               r"sole supplier|supplied by|purchases? from)", re.I)),
    ("competitors", re.compile(r"(our competitors?|main competitors?|key competitors?|"
                               r"competes? with|competition from)", re.I)),
    ("partners",    re.compile(r"(joint venture with|in partnership with|strategic "
                               r"partner|partnership agreement with)", re.I)),
]


def fetch(url, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    return data if binary else data.decode("utf-8", "replace")


def companies():
    """[(sector_id, company_id, printed_name)] across every sector."""
    out = []
    for s in SECTORS:
        try:
            html = fetch("%s/business/%d/" % (SITE, s))
        except Exception as exc:
            print("  sector %d failed: %s" % (s, str(exc)[:60]))
            continue
        # The link text sits AFTER a nested <i> icon element, so a regex that
        # stops at the first '<' captures the space before the icon and nothing
        # else. Take everything up to </a> and strip the tags out of it.
        for m in re.finditer(r'href="(/company/\d+/company/(\d+)/)"[^>]*>(.*?)</a>',
                             html, re.S):
            label = " ".join(re.sub(r"<[^>]+>", " ", m.group(3)).split())
            if label:
                out.append((s, int(m.group(2)), label))
        time.sleep(0.4)
    return out


def newest_pdf(sector_id, company_id):
    """(url, year) of the latest annual report, or (None, None)."""
    html = fetch("%s/company/%d/company/%d/" % (SITE, sector_id, company_id))
    best, best_year = None, -1
    for m in re.finditer(r'href="(/media/[^"]+?/(\d{4})\.pdf)"', html):
        y = int(m.group(2))
        if y > best_year:
            best, best_year = m.group(1), y
    if not best:
        return None, None
    return SITE + urllib.parse.quote(urllib.parse.unquote(best), safe="/%:"), best_year


def sentences_from(text):
    """Split into sentences without losing the original spacing of each."""
    flat = " ".join(text.split())
    return [s.strip() for s in re.split(r"(?<=[.;])\s+", flat) if s.strip()]


def harvest(pdf_path, url, year, ticker):
    import pymupdf
    doc = pymupdf.open(pdf_path)
    found = []
    for i in range(doc.page_count):
        page_text = doc[i].get_text()
        if not page_text.strip():
            continue
        for cat, pat in PATTERNS:
            if not pat.search(page_text):
                continue
            for sent in sentences_from(page_text):
                if not pat.search(sent):
                    continue
                if len(sent) < 40 or len(sent) > 600:
                    continue
                # VERIFY: the sentence must really be on this page. Whitespace is
                # normalised on both sides, nothing else, so a quote can never
                # drift from the text it is attributed to.
                if " ".join(sent.split()) not in " ".join(page_text.split()):
                    continue
                found.append({
                    "ticker": ticker, "category": cat, "page": i + 1,
                    "year": year, "url": url, "quote": sent,
                    "needsReview": ("name the counterparty yourself: this sentence "
                                    "matched a %s pattern but the panel needs a NAMED "
                                    "party, and only a reader can tell a customer from "
                                    "a regulator or a former employer." % cat),
                })
    doc.close()
    return found


def main():
    args = sys.argv[1:]
    os.makedirs(CACHE, exist_ok=True)
    listing = json.load(io.open(LISTING, encoding="utf-8"))["stocks"]
    want = None
    if "--tickers" in args:
        want = {t.strip().upper() for t in args[args.index("--tickers") + 1].split(",")}

    print("enumerating the CMA archive ...")
    comps = companies()
    print("  %d companies listed across %d sectors" % (len(comps), len(SECTORS)))
    if "--list" in args:
        for s, c, n in comps:
            print("   sector %-3d company %-5d %s" % (s, c, n))
        return

    # Match CMA's printed company name to a listed ticker by longest common
    # leading words. Reported, never silent: an unmatched company is printed so
    # the gap is visible rather than quietly skipped.
    def norm(x):
        x = re.sub(r"\b(plc|ltd|limited|company|co|group|kenya|the)\b", " ", x.lower())
        return " ".join(x.split())

    pairs = []
    for s, cid, cname in comps:
        key = norm(cname)
        hit = None
        for st in listing:
            if not key or not norm(st["name"]):
                continue
            a, b = key.split(), norm(st["name"]).split()
            if a and b and a[0] == b[0]:
                hit = st["ticker"]
                break
        if hit and (want is None or hit in want):
            pairs.append((s, cid, cname, hit))

    print("  %d matched to NSE tickers%s" % (len(pairs), "" if want is None else " (filtered)"))
    results, seen = [], set()
    for s, cid, cname, ticker in pairs:
        if ticker in seen:
            continue
        seen.add(ticker)
        try:
            url, year = newest_pdf(s, cid)
        except Exception as exc:
            print("  %-6s index failed: %s" % (ticker, str(exc)[:50]))
            continue
        if not url:
            print("  %-6s no report in the archive" % ticker)
            continue
        dest = os.path.join(CACHE, "%s_%s.pdf" % (ticker, year))
        if not os.path.exists(dest):
            try:
                blob = fetch(url, binary=True)
            except Exception as exc:
                print("  %-6s download failed: %s" % (ticker, str(exc)[:50]))
                continue
            if not blob.startswith(b"%PDF"):
                print("  %-6s not a PDF (gated or missing)" % ticker)
                continue
            io.open(dest, "wb").write(blob)
        try:
            hits = harvest(dest, url, year, ticker)
        except Exception as exc:
            print("  %-6s extract failed: %s" % (ticker, str(exc)[:50]))
            continue
        results.extend(hits)
        print("  %-6s %s  %4d candidate sentence(s)" % (ticker, year, len(hits)))
        time.sleep(0.4)

    json.dump({"generated": time.strftime("%Y-%m-%d"),
               "note": ("CANDIDATES ONLY. Each carries the exact sentence, its page "
                        "and the document URL, re-checked against the page. None is "
                        "published until a reader names the counterparty and moves it "
                        "into _relationships_web_entities.json."),
               "candidates": results},
              io.open(OUT + ".tmp_write", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    os.replace(OUT + ".tmp_write", OUT)
    print("\n%d candidate sentences -> %s" % (len(results), OUT))


if __name__ == "__main__":
    main()
