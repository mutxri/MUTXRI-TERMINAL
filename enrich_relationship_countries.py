#!/usr/bin/env python3
"""enrich_relationship_countries.py - add `country` to every relationship record.

WHY THIS IS A PASS OVER THE BUILT FILES rather than a change inside
build_relationships.py. Four separate miners write into
static_data/relationships_<EX>.json: the hand curated filing reader, the news
miner, the NSE miner and the web harvester, plus the generated industry and
sector bases. A country resolved in one of them would be missing from the other
five. One pass over the finished file reaches every record by construction, and
re-running it after any miner keeps the whole file consistent.

It writes two fields on each entity and never touches anything else:

    country       ISO 3166-1 alpha-2, or absent when none was established
    countryBasis  the sentence that justifies it, or the reason there is none

THE BASIS IS STORED, NOT JUST THE CODE. A two letter code on a screen is a
claim about a company, and six months from now nobody will remember whether "DE"
beside Siemens came from a filing, a lookup or a guess. The sentence travels
with it.

Run:  python enrich_relationship_countries.py           (writes)
      python enrich_relationship_countries.py --dry     (reports, writes nothing)
"""

import io
import json
import os
import sys
import collections

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import relationship_countries as RC

EXCHANGES = ["NSE", "NGX", "JSE", "EGX"]
CATEGORIES = ["customers", "suppliers", "competitors", "partners"]
HERE = os.path.dirname(os.path.abspath(__file__))


def path_for(ex):
    return os.path.join(HERE, "static_data", "relationships_%s.json" % ex)


def main():
    dry = "--dry" in sys.argv
    grand = collections.Counter()
    unresolved = collections.Counter()

    for ex in EXCHANGES:
        p = path_for(ex)
        if not os.path.exists(p):
            print("%s: no file at %s" % (ex, p))
            continue
        with io.open(p, encoding="utf-8") as fh:
            doc = json.load(fh)

        secs = doc.get("securities") or {}
        n = resolved = generic = unknown = 0
        by_country = collections.Counter()

        for key in secs:
            sec = secs[key]
            if not isinstance(sec, dict):
                continue
            for cat in CATEGORIES:
                rows = sec.get(cat)
                if not isinstance(rows, list):
                    continue
                for e in rows:
                    if not isinstance(e, dict):
                        continue
                    n += 1
                    iso, basis = RC.resolve(e)
                    if iso:
                        e["country"] = iso
                        resolved += 1
                        by_country[iso] += 1
                    else:
                        # An entity that had a country from an earlier run and
                        # resolves to none now has it REMOVED, so a correction to
                        # the map actually corrects the file instead of leaving
                        # the old claim standing beside the new reason.
                        e.pop("country", None)
                        if "not a company" in basis:
                            generic += 1
                        else:
                            unknown += 1
                            unresolved[str(e.get("name") or "")] += 1
                    e["countryBasis"] = basis

        # The file says what the pass did, in the file, so a reader of the data
        # does not have to find this script to know why a blank is blank.
        doc["countryCoverage"] = {
            "entities": n,
            "withCountry": resolved,
            "notACompany": generic,
            "noCountryEstablished": unknown,
            "byCountry": dict(by_country.most_common()),
            "method": ("A listed counterparty takes the country of the board it is listed on. "
                       "A company in the curated map takes the country stated there, with its "
                       "basis. A label naming a kind of counterparty rather than a company gets "
                       "none. Nothing is inferred from a name's spelling or from the country of "
                       "the issuer the record is filed under."),
        }

        grand["entities"] += n
        grand["withCountry"] += resolved
        grand["notACompany"] += generic
        grand["noCountryEstablished"] += unknown

        print("%s: %d entities -> %d with a country, %d not a company, %d unresolved  %s"
              % (ex, n, resolved, generic, unknown,
                 " ".join("%s=%d" % kv for kv in by_country.most_common(6))))

        if not dry:
            tmp = p + ".tmp"
            with io.open(tmp, "w", encoding="utf-8", newline="") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, p)

    print("")
    print("TOTAL %d entities: %d carry a country, %d are not companies, %d unresolved"
          % (grand["entities"], grand["withCountry"], grand["notACompany"],
             grand["noCountryEstablished"]))
    if unresolved:
        print("")
        print("Unresolved company-like names, most frequent first. Each is a candidate")
        print("for COMPANY_COUNTRY in relationship_countries.py, with its basis:")
        for nm, c in unresolved.most_common(25):
            print("  %4d  %s" % (c, nm))
    if dry:
        print("")
        print("--dry: nothing was written.")


if __name__ == "__main__":
    main()
