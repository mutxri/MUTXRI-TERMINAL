#!/usr/bin/env python3
"""relationship_countries.py - resolve the country of a counterparty, or decline to.

The counterparty columns of the market sheet want what a dealing terminal shows
beside a name: a two letter country code. This decides that code, for every
entity in static_data/relationships_<EX>.json, in three steps and in this order.

  1. THE ENTITY IS ITSELF A LISTED SECURITY ON ONE OF OUR BOARDS. 4,277 of the
     9,457 entities carry `exchange`, written by the miner that matched the name
     to a listing. The board decides the country and no judgement is involved.

  2. THE ENTITY IS A COMPANY IN THE CURATED MAP BELOW. Each entry names the
     basis for its country: where the company is incorporated, or where it is
     headquartered when those differ and the headquarters is the better answer.
     A company is in this map only where its country is not in dispute.

  3. NOTHING. A great many "entities" in these files are not companies at all:
     "Distributors", "Market makers", "Retail investors", "Construction
     contractors", "Industry supply chain". They are segment labels produced by
     the generated bases. A segment has no country, so it gets none, and the
     reason is recorded so a later reader does not mistake the blank for a
     company we failed to look up.

WHAT THIS FILE WILL NOT DO. It will not guess from a name's language, its
spelling, or the country of the issuer it is filed under. A supplier named in a
Kenyan annual report is not thereby Kenyan, and "Meghmani LLP" is not Indian
because it reads that way. Where the evidence does not decide it, the answer is
no country, which the panel draws as nothing at all.
"""

import re

# A board is in one country, and the miner that wrote `exchange` matched the
# entity to an actual listing on it.
EXCHANGE_COUNTRY = {"NSE": "KE", "NGX": "NG", "JSE": "ZA", "EGX": "EG"}

# name (normalised) -> (ISO 3166-1 alpha-2, basis)
# Only companies whose country is not in dispute. The basis is the sentence that
# justifies the code, and it is carried into the data so the claim travels with
# the figure rather than living only here.
COMPANY_COUNTRY = {
    # --- technology and telecoms equipment
    "siemens":                  ("DE", "Siemens AG, incorporated and headquartered in Germany"),
    "siemens healthineers":     ("DE", "Siemens Healthineers AG, incorporated and headquartered in Germany"),
    "abb":                      ("CH", "ABB Ltd, incorporated and headquartered in Switzerland"),
    "microsoft":                ("US", "Microsoft Corporation, incorporated in the United States"),
    "oracle":                   ("US", "Oracle Corporation, incorporated in the United States"),
    "dell technologies":        ("US", "Dell Technologies Inc., incorporated in the United States"),
    "ibm":                      ("US", "International Business Machines Corporation, United States"),
    "cisco":                    ("US", "Cisco Systems, Inc., incorporated in the United States"),
    "sap":                      ("DE", "SAP SE, incorporated and headquartered in Germany"),
    "intel":                    ("US", "Intel Corporation, incorporated in the United States"),
    "qualcomm":                 ("US", "Qualcomm Incorporated, United States"),
    "huawei":                   ("CN", "Huawei Technologies Co., Ltd., headquartered in Shenzhen, China"),
    "nokia":                    ("FI", "Nokia Corporation, incorporated and headquartered in Finland"),
    "ericsson":                 ("SE", "Telefonaktiebolaget LM Ericsson, incorporated in Sweden"),
    "samsung electronics":      ("KR", "Samsung Electronics Co., Ltd., incorporated in South Korea"),
    "temenos":                  ("CH", "Temenos AG, incorporated and headquartered in Switzerland"),
    "ncr atleos":               ("US", "NCR Atleos Corporation, incorporated in the United States"),
    "amadeus it group":         ("ES", "Amadeus IT Group, S.A., incorporated and headquartered in Spain"),
    "alphabet":                 ("US", "Alphabet Inc., incorporated in the United States"),
    "google":                   ("US", "Google LLC, a subsidiary of Alphabet Inc., United States"),
    "amazon":                   ("US", "Amazon.com, Inc., incorporated in the United States"),
    "apple":                    ("US", "Apple Inc., incorporated in the United States"),
    "meta platforms":           ("US", "Meta Platforms, Inc., incorporated in the United States"),

    # --- data, payments and market infrastructure
    "bloomberg":                ("US", "Bloomberg L.P., headquartered in New York, United States"),
    "refinitiv":                ("GB", "Refinitiv, headquartered in London and part of London Stock Exchange Group"),
    "nasdaq":                   ("US", "Nasdaq, Inc., incorporated in the United States"),
    "visa":                     ("US", "Visa Inc., incorporated in the United States"),
    "mastercard":               ("US", "Mastercard Incorporated, incorporated in the United States"),
    "paypal holdings":          ("US", "PayPal Holdings, Inc., incorporated in the United States"),
    "western union":            ("US", "The Western Union Company, incorporated in the United States"),

    # --- industrials, energy and materials
    "caterpillar":              ("US", "Caterpillar Inc., incorporated in the United States"),
    "sandvik":                  ("SE", "Sandvik AB, incorporated and headquartered in Sweden"),
    "atlas copco":              ("SE", "Atlas Copco AB, incorporated and headquartered in Sweden"),
    "halliburton":              ("US", "Halliburton Company, incorporated in the United States"),
    "schlumberger":             ("US", "SLB (Schlumberger Limited), headquartered in Houston, United States"),
    "shell":                    ("GB", "Shell plc, incorporated in the United Kingdom and headquartered in London"),
    "totalenergies":            ("FR", "TotalEnergies SE, incorporated and headquartered in France"),
    "ball corporation":         ("US", "Ball Corporation, incorporated in the United States"),
    "o-i glass":                ("US", "O-I Glass, Inc., incorporated in the United States"),

    # --- consumer, health and insurance
    "unilever":                 ("GB", "Unilever PLC, incorporated in the United Kingdom since the 2020 unification"),
    "nestle":                   ("CH", "Nestle S.A., incorporated and headquartered in Switzerland"),
    "procter & gamble":         ("US", "The Procter & Gamble Company, incorporated in the United States"),
    "johnson & johnson":        ("US", "Johnson & Johnson, incorporated in the United States"),
    "roche":                    ("CH", "Roche Holding AG, incorporated and headquartered in Switzerland"),
    "coca-cola":                ("US", "The Coca-Cola Company, incorporated in the United States"),
    "pepsico":                  ("US", "PepsiCo, Inc., incorporated in the United States"),
    "diageo":                   ("GB", "Diageo plc, incorporated in the United Kingdom"),
    "heineken":                 ("NL", "Heineken N.V., incorporated and headquartered in the Netherlands"),
    "anheuser-busch inbev":     ("BE", "Anheuser-Busch InBev SA/NV, incorporated and headquartered in Belgium"),
    "munich re":                ("DE", "Munchener Ruckversicherungs-Gesellschaft AG, Germany"),
    "swiss re":                 ("CH", "Swiss Re Ltd, incorporated and headquartered in Switzerland"),
    "ubs ag":                   ("CH", "UBS AG, incorporated and headquartered in Switzerland"),

    # --- telecoms operators
    "vodafone":                 ("GB", "Vodafone Group Plc, incorporated in the United Kingdom"),
    "orange":                   ("FR", "Orange S.A., incorporated and headquartered in France"),
    "bharti airtel":            ("IN", "Bharti Airtel Limited, incorporated in India"),

    # --- surfaced by the first enrichment pass as frequent and unresolved
    "yara":                     ("NO", "Yara International ASA, incorporated and headquartered in Norway"),
    "syngenta":                 ("CH", "Syngenta AG, incorporated and headquartered in Basel, Switzerland"),
    "reuters":                  ("GB", "Reuters, the news agency headquartered in London, a division of Thomson Reuters"),
    "agence france-presse":     ("FR", "Agence France-Presse, headquartered in Paris, France"),
    "bridgestone":              ("JP", "Bridgestone Corporation, incorporated and headquartered in Japan"),
    "bosch":                    ("DE", "Robert Bosch GmbH, incorporated and headquartered in Germany"),
    "vivo energy":              ("GB", "Vivo Energy plc, incorporated in the United Kingdom"),
    "lafarge africa":           ("NG", "Lafarge Africa Plc, incorporated in Nigeria and listed on the NGX"),
    "dangote cement":           ("NG", "Dangote Cement Plc, incorporated in Nigeria and listed on the NGX"),
    "equity bank kenya":        ("KE", "Equity Bank Kenya Limited, licensed by the Central Bank of Kenya"),
    "ncba bank kenya":          ("KE", "NCBA Bank Kenya PLC, licensed by the Central Bank of Kenya"),
    "stanbic bank kenya":       ("KE", "Stanbic Bank Kenya Limited, licensed by the Central Bank of Kenya"),
    "i&m bank":                 ("KE", "I&M Bank Limited, licensed by the Central Bank of Kenya"),
    "diamond trust bank kenya": ("KE", "Diamond Trust Bank Kenya Limited, licensed by the Central Bank of Kenya"),

    # --- named on the flagship securities' own counterparty lists
    "motorola solutions":       ("US", "Motorola Solutions, Inc., incorporated in the United States"),
    "jamii telecommunications": ("KE", "Jamii Telecommunications Limited, licensed and operating in Kenya"),
    "wananchi":                 ("KE", "Wananchi Group, headquartered in Nairobi, Kenya"),
    "starlink":                 ("US", "Starlink, a satellite internet service of Space Exploration Technologies Corp., United States"),
    "airtel kenya":             ("KE", "Airtel Networks Kenya Limited, licensed and operating in Kenya"),
    # DELIBERATELY ABSENT: "MTN" and "Telkom" on their own. Telkom is Telkom Kenya
    # on an NSE record and Telkom SA on a JSE one, and this map is keyed on the
    # name alone, so a single code would be wrong on one board or the other. A
    # name that means two companies gets no country until the record says which.
}

# A label naming a KIND of counterparty rather than a company. These are the
# generated bases' own vocabulary and they are the majority of what is left once
# the listed securities are resolved.
GENERIC_WORDS = (
    "distributors", "contractors", "exchanges", "investors", "makers",
    "depositors", "borrowers", "policyholders", "clients", "customers",
    "tenants", "managers", "providers", "operators", "integrators", "dealers",
    "senders", "agents", "advertisers", "buyers", "households", "schemes",
    "banks", "insurers", "refiners", "smelters", "peers", "traders",
    "supply chain", "trade", "index provider", "arrangements", "users",
    "subscribers", "hospitals and clinics", "tour operators", "travel agents",
    "developers", "chains", "consumers", "offtakers", "producers", "groups",
    "owners", "networks", "firms", "institutions", "merchants", "farmers",
    "retailers", "wholesalers", "importers", "exporters", "suppliers",
    "manufacturers", "miners", "lenders", "savers", "landlords", "regulators",
)

_SUFFIXES = re.compile(
    r"\b(plc|ltd|limited|inc|incorporated|corp|corporation|company|co|holdings?|"
    r"group|ag|sa|s\.a|nv|n\.v|se|ab|asa|oyj|llc|llp|lp|pvt|private|gmbh|spa|"
    r"bhd|pjsc|sae|s\.a\.e)\b\.?", re.I)


def normalise(name):
    """Fold a company name to the key this module matches on."""
    s = str(name or "").lower().strip()
    s = s.replace("’", "'").replace("–", "-").replace("—", "-")
    s = re.sub(r"\(.*?\)", " ", s)            # drop a parenthetical such as "(UK)"
    s = _SUFFIXES.sub(" ", s)
    s = re.sub(r"[.,/]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# THE MAP IS KEYED ON THE NORMALISED FORM, BUILT HERE. The keys above are
# written the way a person writes a company name, and normalise() strips exactly
# the words that several of them end in: "Ball Corporation" folds to "ball",
# "Amadeus IT Group" to "amadeus it", "UBS AG" to "ubs". Matching the raw keys
# against a normalised name therefore missed every one of them. The first pass
# left 83 Ball Corporation rows and 15 Amadeus rows unresolved while both sat in
# the map. Fold the keys once, at import, and the two sides meet.
def _build_index():
    out = {}
    for k, v in COMPANY_COUNTRY.items():
        out[normalise(k)] = v
        out[k] = v
    return out


def is_generic(name):
    s = normalise(name)
    if not s:
        return True
    for w in GENERIC_WORDS:
        if s == w or s.endswith(" " + w) or w in s.split(" and "):
            return True
    return False


def resolve(entity):
    """Return (iso2_or_None, basis). `entity` is one relationship record."""
    ex = str((entity or {}).get("exchange") or "").upper()
    if ex in EXCHANGE_COUNTRY:
        return EXCHANGE_COUNTRY[ex], ("listed on %s, the exchange the miner matched this name to" % ex)

    name = (entity or {}).get("name")
    key = normalise(name)
    hit = INDEX.get(key)
    if hit:
        return hit[0], hit[1]

    if is_generic(name):
        return None, "not a company: this names a kind of counterparty, which has no country"

    return None, "no country established from a source; none is guessed from the name"


# Built after normalise() exists, and used by resolve() above.
INDEX = _build_index()
